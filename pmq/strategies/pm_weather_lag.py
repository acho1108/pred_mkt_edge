"""Temperature-lag NO buying on Polymarket daily temperature markets.

Same edge as weather_lag (Kalshi), different venue and observation feed.
Polymarket lists ~30 cities worldwide; each resolves against a city-specific
source (e.g. Hong Kong Observatory's Daily Extract, Weather Underground for
US cities) — NOT one uniform feed. Our observations come from airport METARs
(aviationweather.gov, public), which is a PROXY for those sources: a
downtown observatory can read 1-2°C off the airport. Therefore this strategy
demands much fatter margins than the Kalshi version (obs must beat the
strike boundary by >= buffer_c/buffer_f) and runs paper-first so the
dashboard measures the proxy's miss rate before any capital decision.

The deterministic gate is shared with weather_lag: highs only rise during
the day, lows only fall.
"""
from __future__ import annotations

import re
import time as time_module
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from ..data import polymarket as pm
from ..http import get_json
from ..models import Signal
from .weather_lag import yes_impossible

# city name as it appears in questions -> (ICAO station, IANA timezone)
CITY_STATIONS: dict[str, tuple[str, str]] = {
    "Amsterdam": ("EHAM", "Europe/Amsterdam"),
    "Ankara": ("LTAC", "Europe/Istanbul"),
    "Atlanta": ("KATL", "America/New_York"),
    "Austin": ("KAUS", "America/Chicago"),
    "Beijing": ("ZBAA", "Asia/Shanghai"),
    "Buenos Aires": ("SAEZ", "America/Argentina/Buenos_Aires"),
    "Busan": ("RKPK", "Asia/Seoul"),
    "Chengdu": ("ZUUU", "Asia/Shanghai"),
    "Chicago": ("KORD", "America/Chicago"),
    "Chongqing": ("ZUCK", "Asia/Shanghai"),
    "Dallas": ("KDAL", "America/Chicago"),
    "Denver": ("KBKF", "America/Denver"),
    "Guangzhou": ("ZGGG", "Asia/Shanghai"),
    "Helsinki": ("EFHK", "Europe/Helsinki"),
    "Hong Kong": ("VHHH", "Asia/Hong_Kong"),
    "Houston": ("KHOU", "America/Chicago"),
    "Istanbul": ("LTFM", "Europe/Istanbul"),
    "Jakarta": ("WIHH", "Asia/Jakarta"),
    "Kuala Lumpur": ("WMKK", "Asia/Kuala_Lumpur"),
    "London": ("EGLC", "Europe/London"),
    "Los Angeles": ("KLAX", "America/Los_Angeles"),
    "Lucknow": ("VILK", "Asia/Kolkata"),
    "Madrid": ("LEMD", "Europe/Madrid"),
    "Mexico City": ("MMMX", "America/Mexico_City"),
    "Miami": ("KMIA", "America/New_York"),
    "Milan": ("LIMC", "Europe/Rome"),
    "Moscow": ("UUEE", "Europe/Moscow"),
    "Munich": ("EDDM", "Europe/Berlin"),
    "New York City": ("KLGA", "America/New_York"),
    "Paris": ("LFPG", "Europe/Paris"),
    "Qingdao": ("ZSQD", "Asia/Shanghai"),
    "San Francisco": ("KSFO", "America/Los_Angeles"),
    "Sao Paulo": ("SBGR", "America/Sao_Paulo"),
    "Seattle": ("KSEA", "America/Los_Angeles"),
    "Seoul": ("RKSI", "Asia/Seoul"),
    "Shanghai": ("ZSPD", "Asia/Shanghai"),
    "Shenzhen": ("ZGSZ", "Asia/Shanghai"),
    "Singapore": ("WSSS", "Asia/Singapore"),
    "Taipei": ("RCSS", "Asia/Taipei"),
    "Tel Aviv": ("LLBG", "Asia/Jerusalem"),
    "Tokyo": ("RJTT", "Asia/Tokyo"),
    "Toronto": ("CYYZ", "America/Toronto"),
    "Warsaw": ("EPWA", "Europe/Warsaw"),
    "Wellington": ("NZWN", "Pacific/Auckland"),
    "Wuhan": ("ZHHH", "Asia/Shanghai"),
}

_Q_RE = re.compile(
    r"Will the (highest|lowest) temperature in (.+?) be (.+?) on ([A-Za-z]+ \d{1,2})\?"
)
_MONTHS = {m: i + 1 for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june",
     "july", "august", "september", "october", "november", "december"])}


def parse_question(question: str, end_date_iso: str | None) -> dict | None:
    m = _Q_RE.match(question or "")
    if not m:
        return None
    kind = "high" if m.group(1) == "highest" else "low"
    city, strike_text, date_text = m.group(2), m.group(3), m.group(4)
    if city not in CITY_STATIONS:
        return None

    unit = "F" if "°F" in strike_text else "C"
    st = ft = cap = None
    r = re.match(r"between (\d+(?:\.\d+)?)-(\d+(?:\.\d+)?)°", strike_text)
    if r:
        st, ft, cap = "between", float(r.group(1)), float(r.group(2))
    else:
        r = re.match(r"(\d+(?:\.\d+)?)°[CF] or below", strike_text)
        if r:
            # YES iff value rounds to <= x  <=>  'less' with cap = x+1
            st, cap = "less", float(r.group(1)) + 1
        else:
            r = re.match(r"(\d+(?:\.\d+)?)°[CF] or higher", strike_text)
            if r:
                st, ft = "greater", float(r.group(1)) - 1
            else:
                r = re.match(r"(\d+(?:\.\d+)?)°[CF]$", strike_text.strip())
                if r:
                    st, ft, cap = "between", float(r.group(1)), float(r.group(1))
    if st is None:
        return None

    try:
        month_name, day = date_text.split()
        year = int((end_date_iso or "2026")[:4])
        target = date(year, _MONTHS[month_name.lower()], int(day))
    except (KeyError, ValueError):
        return None
    station, tz = CITY_STATIONS[city]
    return {
        "temperature_kind": kind, "strike_type": st, "floor": ft, "cap": cap,
        "unit": unit, "city": city, "station": station, "tz": tz, "date": target,
    }


# --- METAR observations (proxy for the venue's resolution source) ---
_metar_cache: dict[str, tuple[float, list]] = {}
_METAR_TTL = 120.0


def _metars(station: str) -> list:
    now = time_module.time()
    cached = _metar_cache.get(station)
    if cached and now - cached[0] < _METAR_TTL:
        return cached[1]
    try:
        data = get_json(
            "https://aviationweather.gov/api/data/metar",
            params={"ids": station, "format": "json", "hours": 40},
        )
    except RuntimeError:
        return cached[1] if cached else []
    _metar_cache[station] = (now, data or [])
    return data or []


def observed_extreme(parsed: dict) -> dict | None:
    """Observed high/low so far for the market's local civil day, in market units."""
    tz = ZoneInfo(parsed["tz"])
    day_start = datetime.combine(parsed["date"], time.min, tzinfo=tz)
    day_end = day_start + timedelta(days=1)
    now = datetime.now(timezone.utc)
    if now < day_start.astimezone(timezone.utc):
        return None

    temps = []
    for ob in _metars(parsed["station"]):
        t = ob.get("temp")
        ts = ob.get("obsTime")
        if t is None or ts is None:
            continue
        dt = datetime.fromtimestamp(ts, tz=timezone.utc)
        if day_start.astimezone(timezone.utc) <= dt < day_end.astimezone(timezone.utc):
            temps.append(float(t))
    if len(temps) < 3:
        return None
    extreme_c = min(temps) if parsed["temperature_kind"] == "low" else max(temps)
    value = extreme_c * 9 / 5 + 32 if parsed["unit"] == "F" else extreme_c
    return {
        "observed_temperature_f": round(value, 2),  # in market units despite the key name
        "observation_window_complete": now >= day_end.astimezone(timezone.utc),
        "observation_count": len(temps),
    }


def scan(cfg: dict, events: list[dict], books_cache: dict, open_market_ids: set[str]) -> list[Signal]:
    p = cfg["strategies"]["pm_weather_lag"]
    signals: list[Signal] = []

    for ev in events:
        for m in ev.get("markets", []):
            q = m.get("question") or ""
            if "temperature" not in q or not pm.is_tradeable(m):
                continue
            if m.get("conditionId") in open_market_ids:
                continue
            parsed = parse_question(q, m.get("endDate"))
            if parsed is None:
                continue
            # HIGHS ONLY: "lowest temperature on day X" is ambiguous across
            # sources (night-before vs night-after conventions) and produced
            # this strategy's only loss (Paris 17°C, 2026-07-08, -$68 vs
            # METAR showing a 20°C minimum). Highs have no such ambiguity.
            if parsed["temperature_kind"] != "high":
                continue
            obs = observed_extreme(parsed)
            if obs is None:
                continue
            buffer = p["buffer_f"] if parsed["unit"] == "F" else p["buffer_c"]
            ok, reason = yes_impossible(parsed, obs, buffer)
            if not ok:
                continue

            tokens = dict(pm.market_tokens(m))
            no_tid = tokens.get("No")
            book = books_cache.get(no_tid) if no_tid else None
            if book is None or book.best_ask is None:
                continue
            ask = book.best_ask
            fee = pm.taker_fee_per_share(m, ask)
            if ask > p["max_no_price"]:
                continue
            # Market-disagreement guard: our observations are a PROXY for the
            # resolution source. If the market prices YES above ~50% while we
            # claim YES is impossible, the market probably knows something the
            # proxy doesn't (Paris lesson). Genuine lag looks like NO at
            # 0.5-0.95, not NO at 0.02.
            if ask < p.get("min_no_price", 0.50):
                continue
            ev_per_dollar = (1 - ask - fee) / (ask + fee)
            if ev_per_dollar < p["min_ev_per_dollar"]:
                continue
            # Cap the walk near the top of book — never chase a thin ladder.
            limit = min(p["max_no_price"], ask + 0.05)
            depth_usd = sum(l.price * l.size for l in book.asks if l.price <= limit)
            signals.append(
                Signal(
                    strategy="pm_weather_lag",
                    venue="polymarket",
                    market_id=m["conditionId"],
                    token_id=no_tid,
                    market_name=f"{q} [No]",
                    side="buy",
                    limit_price=limit,
                    size_usd=min(depth_usd, p["max_order_usd"]),
                    edge=round(ev_per_dollar, 4),
                    note=f"{reason}; METAR n={obs['observation_count']}, NO ask {ask:.3f}",
                    fee_rate_bps=int(m.get("takerBaseFee") or 0),
                )
            )
    return signals
