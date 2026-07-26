"""NWS recorded-observation source for daily station high/low temperatures.

Ported from the user's kalshiweather project (weather_sources.py), which
validated these mechanics in production dry-runs:

- Kalshi temperature markets settle on the NWS Daily Climatological Report
  (CLI) integer for a specific station. The climate day runs midnight to
  midnight in LOCAL STANDARD time (not DST civil time): a Chicago climate
  day is 06Z-06Z year-round, appearing as 1AM-1AM during CDT.
- Live signals use the station observation time series (api.weather.gov),
  never the CLI text product: afternoon "TODAY" CLIs are partial-day
  summaries and triggered losing trades in the prior project.
- Observations arrive in Celsius and are converted; settlement rounds
  half-up to whole Fahrenheit degrees.
"""
from __future__ import annotations

import time as time_module
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from ..http import get_json

NWS_BASE = "https://api.weather.gov"

_CACHE: dict[tuple, tuple[float, dict | None]] = {}
CACHE_TTL_SECONDS = 90


def observed_daily_temperature_f(
    temperature_kind: str, station: str, target_date: date, tz_name: str
) -> dict | None:
    """Recorded high/low so far for the station's climate day, or None.

    Returns observed_temperature_f (the provisional extreme),
    observation_window_complete (climate day over), and count.
    """
    key = (temperature_kind, station, target_date.isoformat())
    now_ts = time_module.time()
    cached = _CACHE.get(key)
    if cached and now_ts - cached[0] < CACHE_TTL_SECONDS:
        return cached[1]

    start_utc, scheduled_end_utc = _climate_day_window_utc(target_date, tz_name)
    now_utc = datetime.now(timezone.utc)
    if now_utc < start_utc:
        return None
    window_complete = now_utc >= scheduled_end_utc
    end_utc = min(now_utc, scheduled_end_utc)

    try:
        data = get_json(
            f"{NWS_BASE}/stations/{station}/observations",
            params={
                "start": start_utc.isoformat().replace("+00:00", "Z"),
                "end": end_utc.isoformat().replace("+00:00", "Z"),
                "limit": 500,
            },
        )
    except RuntimeError:
        return None  # transient NWS failure: no signal is the safe answer

    temps = []
    for feature in data.get("features", []):
        props = feature.get("properties", {})
        temp_c = (props.get("temperature") or {}).get("value")
        if temp_c is not None:
            temps.append(float(temp_c) * 9 / 5 + 32)

    result = None
    if temps:
        observed = min(temps) if temperature_kind == "low" else max(temps)
        result = {
            "station": station,
            "target_date": target_date.isoformat(),
            "temperature_kind": temperature_kind,
            "observed_temperature_f": round(observed, 2),
            "observation_window_complete": window_complete,
            "observation_count": len(temps),
        }
    _CACHE[key] = (now_ts, result)
    return result


def _climate_day_window_utc(target_date: date, tz_name: str) -> tuple[datetime, datetime]:
    return (
        _local_standard_midnight_utc(target_date, tz_name),
        _local_standard_midnight_utc(target_date + timedelta(days=1), tz_name),
    )


def _local_standard_midnight_utc(local_date: date, tz_name: str) -> datetime:
    # January offset = standard time, immune to DST at query time.
    std_offset = datetime(local_date.year, 1, 15, 12, tzinfo=ZoneInfo(tz_name)).utcoffset()
    return (datetime.combine(local_date, time.min) - std_offset).replace(tzinfo=timezone.utc)


def is_climate_day_done(target_date: date, tz_name: str) -> bool:
    return datetime.now(timezone.utc) >= _climate_day_window_utc(target_date, tz_name)[1]
