"""Temperature-lag NO buying on Kalshi daily temperature markets.

Ported from the user's weather/kalshiweather projects — the one strategy
their cross-project post-mortem showed consistently profitable (NO trades:
77.6% WR, +86% ROI in dry-run). This is market-lag arbitrage, not
forecasting: buy NO only when the temperature ALREADY RECORDED by the NWS
station makes YES mathematically impossible, yet NO still trades below $1.

Key mechanics inherited from that project's debugging:
- Settlement rounds half-up to whole °F: strike N maps to boundary N±0.5.
- A provisional daily HIGH only rises, so "high < cap" NO-trades fire as
  soon as the boundary is crossed; "high in range" needs the climate day
  done before the too-low side is safe. LOWs mirror this (only fall).
- 0.25°F buffer absorbs tenths-place revisions near rounding boundaries.
- End-of-day "greater" NO stays disabled by default (their default too):
  late observations trickle in after local midnight and can flip it.
"""
from __future__ import annotations

import re
import time as time_module
from dataclasses import dataclass
from datetime import date, datetime

from ..data import kalshi as ks
from ..data import nws
from ..models import Signal


@dataclass(frozen=True)
class Station:
    code: str
    city: str
    timezone: str


# Kalshi temperature series -> NWS settlement station (from kalshiweather
# market_parser.py, alias variants collapsed). CLI-settled, all °F.
SERIES_STATIONS: dict[str, Station] = {
    "KXHIGHNY": Station("KNYC", "New York", "America/New_York"),
    "KXHIGHTNYC": Station("KNYC", "New York", "America/New_York"),
    "KXHIGHCHI": Station("KMDW", "Chicago", "America/Chicago"),
    "KXHIGHTCHI": Station("KMDW", "Chicago", "America/Chicago"),
    "KXHIGHTSFO": Station("KSFO", "San Francisco", "America/Los_Angeles"),
    "KXHIGHTATL": Station("KATL", "Atlanta", "America/New_York"),
    "KXHIGHTHOU": Station("KHOU", "Houston", "America/Chicago"),
    "KXHIGHHOU": Station("KHOU", "Houston", "America/Chicago"),
    "KXHIGHTLV": Station("KLAS", "Las Vegas", "America/Los_Angeles"),
    "KXPHILHIGH": Station("KPHL", "Philadelphia", "America/New_York"),
    "KXHIGHPHIL": Station("KPHL", "Philadelphia", "America/New_York"),
    "KXHIGHTSATX": Station("KSAT", "San Antonio", "America/Chicago"),
    "KXHIGHDEN": Station("KDEN", "Denver", "America/Denver"),
    "KXHIGHTAUS": Station("KAUS", "Austin", "America/Chicago"),
    "KXHIGHAUS": Station("KAUS", "Austin", "America/Chicago"),
    "KXHIGHTMIA": Station("KMIA", "Miami", "America/New_York"),
    "KXHIGHMIA": Station("KMIA", "Miami", "America/New_York"),
    "KXHIGHTPHX": Station("KPHX", "Phoenix", "America/Phoenix"),
    "KXHIGHPHX": Station("KPHX", "Phoenix", "America/Phoenix"),
    "KXHIGHTSEA": Station("KSEA", "Seattle", "America/Los_Angeles"),
    "KXHIGHTDC": Station("KDCA", "Washington DC", "America/New_York"),
    "KXHIGHTNOLA": Station("KMSY", "New Orleans", "America/Chicago"),
    "KXHIGHLAX": Station("KLAX", "Los Angeles", "America/Los_Angeles"),
    "KXHIGHTDAL": Station("KDFW", "Dallas", "America/Chicago"),
    "KXHIGHTOKC": Station("KOKC", "Oklahoma City", "America/Chicago"),
    "KXHIGHTMIN": Station("KMSP", "Minneapolis", "America/Chicago"),
    "KXLOWNY": Station("KNYC", "New York", "America/New_York"),
    "KXLOWTNYC": Station("KNYC", "New York", "America/New_York"),
    "KXLOWCHI": Station("KMDW", "Chicago", "America/Chicago"),
    "KXLOWTCHI": Station("KMDW", "Chicago", "America/Chicago"),
    "KXLOWTSFO": Station("KSFO", "San Francisco", "America/Los_Angeles"),
    "KXLOWTATL": Station("KATL", "Atlanta", "America/New_York"),
    "KXLOWTHOU": Station("KHOU", "Houston", "America/Chicago"),
    "KXLOWTLV": Station("KLAS", "Las Vegas", "America/Los_Angeles"),
    "KXLOWTPHIL": Station("KPHL", "Philadelphia", "America/New_York"),
    "KXLOWTSATX": Station("KSAT", "San Antonio", "America/Chicago"),
    "KXLOWTDEN": Station("KDEN", "Denver", "America/Denver"),
    "KXLOWTAUS": Station("KAUS", "Austin", "America/Chicago"),
    "KXLOWTMIA": Station("KMIA", "Miami", "America/New_York"),
    "KXLOWTPHX": Station("KPHX", "Phoenix", "America/Phoenix"),
    "KXLOWTSEA": Station("KSEA", "Seattle", "America/Los_Angeles"),
    "KXLOWTDC": Station("KDCA", "Washington DC", "America/New_York"),
    "KXLOWTNOLA": Station("KMSY", "New Orleans", "America/Chicago"),
    "KXLOWTLAX": Station("KLAX", "Los Angeles", "America/Los_Angeles"),
    "KXLOWTBOS": Station("KBOS", "Boston", "America/New_York"),
    "KXLOWTOKC": Station("KOKC", "Oklahoma City", "America/Chicago"),
    "KXLOWTDAL": Station("KDFW", "Dallas", "America/Chicago"),
    "KXLOWTMIN": Station("KMSP", "Minneapolis", "America/Chicago"),
}

# Series with open markets, refreshed hourly (most aliases are retired).
_active_series: tuple[float, list[str]] = (0.0, [])
_ACTIVE_TTL = 3600.0


def _temperature_kind(series_ticker: str) -> str:
    return "low" if re.search(r"KXLOW|KXMIN", series_ticker) else "high"


def _parse_date_from_ticker(ticker: str) -> date | None:
    m = re.search(r"-(\d{2})([A-Z]{3})(\d{2})", ticker.upper())
    if not m:
        return None
    months = {"JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
              "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12}
    mon = months.get(m.group(2))
    if not mon:
        return None
    try:
        return date(2000 + int(m.group(1)), mon, int(m.group(3)))
    except ValueError:
        return None


def fetch_weather_markets() -> list[dict]:
    """Open markets for known temperature series, with parsed metadata."""
    global _active_series
    now = time_module.time()
    series_list = _active_series[1]
    refresh = now - _active_series[0] > _ACTIVE_TTL

    tickers = list(SERIES_STATIONS) if refresh else series_list
    out = []
    seen_active = []
    for st in tickers:
        try:
            res = get_markets_for_series(st)
        except RuntimeError:
            continue
        if res:
            seen_active.append(st)
        for m in res:
            parsed = _parse_market(m, st)
            if parsed:
                out.append(parsed)
    if refresh:
        _active_series = (now, seen_active)
    return out


def get_markets_for_series(series_ticker: str) -> list[dict]:
    from ..http import get_json

    res = get_json(
        f"{ks.BASE}/markets",
        params={"series_ticker": series_ticker, "status": "open", "limit": 100},
    )
    return res.get("markets", [])


def _parse_market(market: dict, series_ticker: str) -> dict | None:
    station = SERIES_STATIONS[series_ticker]
    strike_type = (market.get("strike_type") or "").lower()
    floor = market.get("floor_strike")
    cap = market.get("cap_strike")
    if strike_type not in {"less", "between", "greater"}:
        return None
    if strike_type == "less" and cap is None:
        return None
    if strike_type == "between" and (floor is None or cap is None):
        return None
    if strike_type == "greater" and floor is None:
        return None
    target = _parse_date_from_ticker(market.get("ticker", ""))
    if target is None:
        return None
    return {
        "ticker": market["ticker"],
        "title": market.get("title", ""),
        "temperature_kind": _temperature_kind(series_ticker),
        "strike_type": strike_type,
        "floor": float(floor) if floor is not None else None,
        "cap": float(cap) if cap is not None else None,
        "date": target,
        "station": station,
    }


def yes_impossible(market: dict, obs: dict, buffer_f: float) -> tuple[bool, str]:
    """The deterministic gate (ported from kalshiweather strategy.py).

    Boundaries are half-degree adjusted for NOAA round-half-up settlement.
    Provisional highs are lower bounds (only rise); lows are upper bounds
    (only fall). day_done gates the directions that could still move in.
    """
    kind = market["temperature_kind"]
    st = market["strike_type"]
    t = obs["observed_temperature_f"]
    day_done = obs["observation_window_complete"]
    floor, cap = market["floor"], market["cap"]

    if kind == "high":
        if st == "less":  # YES: CLI high < cap. High only rises.
            return t - (cap - 0.5) >= buffer_f, f"high {t}F already rounds to >= {cap:g}F"
        if st == "between":  # YES: floor <= CLI high <= cap
            if t >= floor - 0.5:
                return t - (cap + 0.5) >= buffer_f, f"high {t}F already rounds above {cap:g}F"
            return day_done and (floor - 0.5) - t >= buffer_f, f"day done, high {t}F rounds below {floor:g}F"
        if st == "greater":  # YES: CLI high > floor — high can still rise; unsafe until day done
            return False, "end-of-day greater-NO disabled (late observations can flip it)"
    else:  # low: provisional low only falls
        if st == "greater":  # YES: CLI low > floor. Low only falls.
            return (floor + 0.5) - t >= buffer_f, f"low {t}F already rounds to <= {floor:g}F"
        if st == "between":
            if t < floor - 0.5:
                return (floor - 0.5) - t >= buffer_f, f"low {t}F already rounds below {floor:g}F"
            return day_done and t - (cap + 0.5) >= buffer_f, f"day done, low {t}F rounds above {cap:g}F"
        if st == "less":  # YES: CLI low < cap — low can still fall; unsafe until day done
            return day_done and t - (cap - 0.5) >= buffer_f, f"day done, low {t}F rounds at/above {cap:g}F"
    return False, "unsupported strike"


def scan(cfg: dict, open_market_ids: set[str]) -> list[Signal]:
    p = cfg["strategies"]["weather_lag"]
    buffer_f = p["obs_buffer_f"]
    signals: list[Signal] = []

    for market in fetch_weather_markets():
        if market["ticker"] in open_market_ids:
            continue
        st = market["station"]
        obs = nws.observed_daily_temperature_f(
            market["temperature_kind"], st.code, market["date"], st.timezone
        )
        if obs is None or obs["observation_count"] < 3:
            continue
        ok, reason = yes_impossible(market, obs, buffer_f)
        if not ok:
            continue

        try:
            book = ks.fetch_orderbook(market["ticker"])["no"]
        except (RuntimeError, KeyError):
            continue
        ask = book.best_ask
        if ask is None or ask > p["max_no_price"]:
            continue
        # Market-disagreement guard (learned twice: Paris -$68, Chicago low
        # -$13): a NO priced under ~25c means the market is >75% sure YES wins
        # against our "impossible" claim — historically the market has been
        # right (QC'd sensor readings, window conventions). Genuine lag is NO
        # at 0.3-0.97, not NO at 0.04.
        if ask < p.get("min_no_price", 0.25):
            continue
        # Deterministic payout $1; EV after Kalshi taker fee must clear floor.
        fee = ks.taker_fee(ask, 1)
        ev_per_dollar = (1 - ask - fee) / (ask + fee)
        if ev_per_dollar < p["min_ev_per_dollar"]:
            continue
        # Cap the book walk near top-of-book; a thin ladder above the best ask
        # doubles average cost without adding certainty.
        limit = min(p["max_no_price"], ask + 0.10)
        depth_usd = sum(l.price * l.size for l in book.asks if l.price <= limit)
        signals.append(
            Signal(
                strategy="weather_lag",
                venue="kalshi",
                market_id=market["ticker"],
                token_id="no",
                market_name=f"{market['title']} [NO]",
                side="buy",
                limit_price=limit,
                size_usd=min(depth_usd, p["max_order_usd"]),
                edge=round(ev_per_dollar, 4),
                note=f"{reason}; obs n={obs['observation_count']}, NO ask {ask:.2f}",
            )
        )
    return signals
