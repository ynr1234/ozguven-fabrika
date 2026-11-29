"""Denizli Başkarcı için çok kaynaklı (Open-Meteo + Met.no + wttr.in) hava durumu servisi."""

import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional
from zoneinfo import ZoneInfo

import httpx

logger = logging.getLogger("kombi-app")

DEFAULT_LAT = 37.772735
DEFAULT_LON = 28.992537
CACHE_TTL_SECONDS = 600
ISTANBUL_TZ = ZoneInfo("Europe/Istanbul")


@dataclass(frozen=True)
class WeatherSnapshot:
    outside_temp_c: Optional[float]
    min_next_3h_temp_c: Optional[float]
    cloud_cover_pct: Optional[float]
    current_solar_wm2: Optional[float]
    max_next_3h_solar_wm2: Optional[float]
    source: str


_cached_snapshot: Optional[WeatherSnapshot] = None
_cached_at: float = 0.0


def _night_solar_if_dark(now_utc: Optional[datetime] = None) -> Optional[float]:
    dt = (now_utc or datetime.now(timezone.utc)).astimezone(ISTANBUL_TZ)
    if dt.hour >= 19 or dt.hour < 6:
        return 0.0
    return None


def _fetch_open_meteo(lat: float, lon: float) -> WeatherSnapshot:
    resp = httpx.get(
        "https://api.open-meteo.com/v1/forecast",
        params={
            "latitude": lat,
            "longitude": lon,
            "current": "temperature_2m,cloud_cover,shortwave_radiation",
            "hourly": "temperature_2m,shortwave_radiation",
            "forecast_hours": 4,
            "timezone": "Europe/Istanbul",
        },
        timeout=8.0,
    )
    resp.raise_for_status()
    data = resp.json()

    current = data.get("current", {})
    hourly = data.get("hourly", {})
    temps = [float(t) for t in (hourly.get("temperature_2m") or [])[:4] if t is not None]
    solars = [float(s) for s in (hourly.get("shortwave_radiation") or [])[:4] if s is not None]

    outside = float(current["temperature_2m"]) if current.get("temperature_2m") is not None else None
    if outside is None:
        raise ValueError("Open-Meteo current.temperature_2m boş döndü.")

    return WeatherSnapshot(
        outside_temp_c=outside,
        min_next_3h_temp_c=min(temps) if temps else None,
        cloud_cover_pct=float(current["cloud_cover"]) if current.get("cloud_cover") is not None else None,
        current_solar_wm2=float(current["shortwave_radiation"]) if current.get("shortwave_radiation") is not None else None,
        max_next_3h_solar_wm2=max(solars) if solars else None,
        source="open-meteo-baskarcı",
    )


def _fetch_met_no(lat: float, lon: float) -> WeatherSnapshot:
    user_agent = os.getenv(
        "WEATHER_USER_AGENT",
        "ozguven-kombi/1.0 (https://github.com/ynr1234/ozguven-fabrika)",
    ).strip()
    resp = httpx.get(
        "https://api.met.no/weatherapi/locationforecast/2.0/compact",
        params={"lat": round(lat, 4), "lon": round(lon, 4)},
        headers={"User-Agent": user_agent},
        timeout=10.0,
    )
    resp.raise_for_status()
    data = resp.json()

    series = (data.get("properties") or {}).get("timeseries") or []
    if not series:
        raise ValueError("Met.no timeseries boş döndü.")

    first_details = ((series[0].get("data") or {}).get("instant") or {}).get("details") or {}
    outside_raw = first_details.get("air_temperature")
    if outside_raw is None:
        raise ValueError("Met.no air_temperature boş döndü.")

    temps = []
    for entry in series[:4]:
        t = (((entry.get("data") or {}).get("instant") or {}).get("details") or {}).get("air_temperature")
        if t is not None:
            temps.append(float(t))

    cloud_raw = first_details.get("cloud_area_fraction")
    return WeatherSnapshot(
        outside_temp_c=float(outside_raw),
        min_next_3h_temp_c=min(temps) if temps else None,
        cloud_cover_pct=float(cloud_raw) if cloud_raw is not None else None,
        current_solar_wm2=_night_solar_if_dark(),
        max_next_3h_solar_wm2=None,
        source="met-no-baskarcı",
    )


def _fetch_wttr_in(lat: float, lon: float) -> WeatherSnapshot:
    resp = httpx.get(
        f"https://wttr.in/{lat:.4f},{lon:.4f}",
        params={"format": "j1"},
        headers={"User-Agent": "ozguven-kombi/1.0"},
        timeout=8.0,
    )
    resp.raise_for_status()
    data = resp.json()

    current_list = data.get("current_condition") or []
    if not current_list or current_list[0].get("temp_C") is None:
        raise ValueError("wttr.in current_condition.temp_C boş döndü.")

    current = current_list[0]
    temps = [float(current["temp_C"])]
    weather_days = data.get("weather") or []
    if weather_days:
        for slot in (weather_days[0].get("hourly") or [])[:4]:
            if slot.get("tempC") is not None:
                temps.append(float(slot["tempC"]))

    cloud_raw = current.get("cloudcover")
    return WeatherSnapshot(
        outside_temp_c=float(current["temp_C"]),
        min_next_3h_temp_c=min(temps) if temps else None,
        cloud_cover_pct=float(cloud_raw) if cloud_raw is not None else None,
        current_solar_wm2=_night_solar_if_dark(),
        max_next_3h_solar_wm2=None,
        source="wttr-baskarcı",
    )


def fetch_outdoor_weather(force: bool = False) -> WeatherSnapshot:
    """Denizli Başkarcı (1045 Sok. bölgesi) anlık ve 3 saatlik öngörü verisini çeker."""
    global _cached_snapshot, _cached_at
    now_mono = time.monotonic()
    if not force and _cached_snapshot is not None and (now_mono - _cached_at) < CACHE_TTL_SECONDS:
        return _cached_snapshot

    lat = float(os.getenv("WEATHER_LAT", str(DEFAULT_LAT)))
    lon = float(os.getenv("WEATHER_LON", str(DEFAULT_LON)))

    providers = (
        ("open-meteo", _fetch_open_meteo),
        ("met.no", _fetch_met_no),
        ("wttr.in", _fetch_wttr_in),
    )

    for name, fetcher in providers:
        try:
            snap = fetcher(lat, lon)
            _cached_snapshot = snap
            _cached_at = now_mono
            return snap
        except Exception as exc:
            logger.warning("Hava durumu (%s) alınamadı: %s", name, exc)

    if _cached_snapshot is not None:
        return _cached_snapshot
    return WeatherSnapshot(
        outside_temp_c=None,
        min_next_3h_temp_c=None,
        cloud_cover_pct=None,
        current_solar_wm2=None,
        max_next_3h_solar_wm2=None,
        source="weather_unavailable",
    )
