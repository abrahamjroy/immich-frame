#!/usr/bin/env python3
"""Digital photo frame for Immich with Apple-style clock and 5-day weather overlay."""

from __future__ import annotations

import argparse
import io
import json
import math
import os
import random
import shutil
import signal
import subprocess
import sys
import threading
import time as time_mod
from dataclasses import dataclass
from datetime import datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from typing import Any

import requests
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageOps
from PySide6 import QtCore, QtGui, QtWidgets

DEFAULT_CONFIG_PATH = Path.home() / ".config" / "immich-frame" / "config.json"

DEFAULT_CONFIG: dict[str, Any] = {
    "immich_url": "http://localhost:2283",
    "immich_api_key": "",
    "interval_seconds": 10,
    "city": "",
    "lat": None,
    "lon": None,
    "temp_unit": "C",
    "screen": None,
    "screen_name": "",
    "thunderbolt_only": False,
    "favorites_only": False,
    "album_id": "",
    "night_start": "23:30",
    "night_end": "07:00",
    "night_power_off": True,
    "weather_effects": True,
    "show_flights": True,
    "show_weather_card": True,
    "show_captions": True,
}

# WMO Weather interpretation codes -> (label, icon_kind)
WMO_CODES: dict[int, tuple[str, str]] = {
    0: ("Clear", "sun"),
    1: ("Mainly Clear", "sun"),
    2: ("Partly Cloudy", "partly"),
    3: ("Overcast", "cloud"),
    45: ("Fog", "fog"),
    48: ("Rime Fog", "fog"),
    51: ("Light Drizzle", "rain"),
    53: ("Drizzle", "rain"),
    55: ("Dense Drizzle", "rain"),
    56: ("Freezing Drizzle", "rain"),
    57: ("Freezing Drizzle", "rain"),
    61: ("Light Rain", "rain"),
    63: ("Rain", "rain"),
    65: ("Heavy Rain", "rain"),
    66: ("Freezing Rain", "rain"),
    67: ("Freezing Rain", "rain"),
    71: ("Light Snow", "snow"),
    73: ("Snow", "snow"),
    75: ("Heavy Snow", "snow"),
    77: ("Snow Grains", "snow"),
    80: ("Showers", "rain"),
    81: ("Rain Showers", "rain"),
    82: ("Heavy Showers", "rain"),
    85: ("Snow Showers", "snow"),
    86: ("Heavy Snow", "snow"),
    95: ("Thunderstorm", "storm"),
    96: ("Thunderstorm", "storm"),
    99: ("Thunderstorm", "storm"),
}


@dataclass
class DayForecast:
    day_name: str
    icon: str
    temp_max: int
    temp_min: int


@dataclass
class WeatherData:
    city: str
    temp: int
    condition: str
    icon: str
    forecast: list[DayForecast]
    sunrise: dt_time | None = None
    sunset: dt_time | None = None
    lat: float | None = None
    lon: float | None = None
    summary: str = ""


@dataclass
class AircraftState:
    callsign: str
    ac_type: str
    lat: float
    lon: float
    alt_ft: int
    gs_kt: float
    track_deg: float
    fetched_mono: float


def map_wmo(code: int) -> tuple[str, str]:
    """Return (condition_label, icon_kind) for a WMO weather code."""
    return WMO_CODES.get(code, ("Cloudy", "cloud"))


def load_config(path: Path = DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    """Load JSON config (creating a template if missing) and apply env overrides."""
    cfg = dict(DEFAULT_CONFIG)
    if path.exists():
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            cfg.update(data)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as fh:
            json.dump(DEFAULT_CONFIG, fh, indent=2)

    env_map = {
        "IMMICH_URL": ("immich_url", str),
        "IMMICH_API_KEY": ("immich_api_key", str),
        "FRAME_CITY": ("city", str),
        "FRAME_LAT": ("lat", float),
        "FRAME_LON": ("lon", float),
        "FRAME_INTERVAL": ("interval_seconds", int),
        "FRAME_SCREEN": ("screen", int),
    }
    for env_key, (cfg_key, caster) in env_map.items():
        val = os.environ.get(env_key)
        if val:
            cfg[cfg_key] = caster(val)
    cfg["immich_url"] = str(cfg["immich_url"]).rstrip("/")
    return cfg


def save_config(path: Path, cfg: dict[str, Any]) -> None:
    """Persist user config cleanly while preserving existing keys and restricted permissions."""
    existing: dict[str, Any] = {}
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                existing = data
        except Exception:
            pass
    existing.update(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
    if os.name == "posix":
        os.chmod(tmp, 0o600)
    tmp.replace(path)


def _parse_iso_time(raw: Any) -> dt_time | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return datetime.fromisoformat(raw).time()
    except ValueError:
        return None


def is_weather_night(now: datetime, weather: WeatherData | None) -> bool:
    """Return True if current local time is before sunrise or after sunset for the location."""
    if weather is not None and weather.sunrise is not None and weather.sunset is not None:
        cur = now.time()
        if weather.sunrise < weather.sunset:
            return cur < weather.sunrise or cur >= weather.sunset
        return weather.sunset <= cur < weather.sunrise
    return now.hour >= 19 or now.hour < 6


def parse_open_meteo(payload: dict[str, Any], city: str) -> WeatherData:
    """Parse Open-Meteo current + daily forecast JSON into WeatherData."""
    current = payload["current"]
    cur_temp = round(float(current["temperature_2m"]))
    cur_label, cur_icon = map_wmo(int(current["weather_code"]))

    daily = payload["daily"]
    times = daily["time"]
    codes = daily["weather_code"]
    highs = daily["temperature_2m_max"]
    lows = daily["temperature_2m_min"]
    sunrises = daily.get("sunrise") or []
    sunsets = daily.get("sunset") or []
    probs = daily.get("precipitation_probability_max") or []
    winds = daily.get("wind_speed_10m_max") or []

    # Build a crisp one-line summary for today (daily[0])
    summary = ""
    if times and highs and lows:
        today_label, _ = map_wmo(int(codes[0])) if codes else (cur_label, cur_icon)
        parts = [f"{today_label} today", f"High {round(float(highs[0]))}° Low {round(float(lows[0]))}°"]
        if probs and probs[0] is not None and int(probs[0]) >= 15:
            parts.append(f"{int(probs[0])}% rain")
        elif winds and winds[0] is not None and float(winds[0]) >= 28.0:
            parts.append("Breezy")
        summary = " · ".join(parts)

    # Index 0 is today; indices 1..5 are the next five days.
    forecast: list[DayForecast] = []
    for idx in range(1, min(6, len(times))):
        dt = datetime.strptime(times[idx], "%Y-%m-%d")
        _, icon = map_wmo(int(codes[idx]))
        forecast.append(
            DayForecast(
                day_name=dt.strftime("%a"),
                icon=icon,
                temp_max=round(float(highs[idx])),
                temp_min=round(float(lows[idx])),
            )
        )

    return WeatherData(
        city=city,
        temp=cur_temp,
        condition=cur_label,
        icon=cur_icon,
        forecast=forecast,
        sunrise=_parse_iso_time(sunrises[0]) if sunrises else None,
        sunset=_parse_iso_time(sunsets[0]) if sunsets else None,
        summary=summary,
    )


def parse_location_input(raw: str) -> tuple[str, float | None, float | None]:
    """Parse UI location text into (city, lat, lon): blank/'auto', 'lat, lon', or city name."""
    text = raw.strip()
    if not text or text.lower() == "auto":
        return ("", None, None)
    parts = [p.strip() for p in text.split(",")]
    if len(parts) == 2:
        try:
            lat, lon = float(parts[0]), float(parts[1])
            if -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0:
                return ("", lat, lon)
        except ValueError:
            pass
    return (text, None, None)


def resolve_location(cfg: dict[str, Any], session: requests.Session) -> tuple[float, float, str]:
    """Resolve (lat, lon, city) from config, city geocoding, or IP geolocation."""
    if cfg.get("lat") is not None and cfg.get("lon") is not None:
        return float(cfg["lat"]), float(cfg["lon"]), str(cfg.get("city") or "Local")

    city = str(cfg.get("city") or "").strip()
    if city:
        resp = session.get(
            "https://geocoding-api.open-meteo.com/v1/search",
            params={"name": city, "count": 1, "language": "en", "format": "json"},
            timeout=10,
        )
        resp.raise_for_status()
        results = resp.json().get("results") or []
        if results:
            hit = results[0]
            return float(hit["latitude"]), float(hit["longitude"]), str(hit.get("name", city))

    providers = [
        ("https://ipwho.is/", "latitude", "longitude"),
        ("http://ip-api.com/json/", "lat", "lon"),
        ("https://ipapi.co/json/", "latitude", "longitude"),
    ]
    last_err: Exception | None = None
    for url, lat_k, lon_k in providers:
        try:
            resp = session.get(url, timeout=8)
            resp.raise_for_status()
            data = resp.json()
            if lat_k in data and lon_k in data:
                return float(data[lat_k]), float(data[lon_k]), str(data.get("city") or "Local")
        except Exception as exc:
            last_err = exc
    raise RuntimeError(f"Location lookup failed: {last_err}")


def fetch_weather(cfg: dict[str, Any], session: requests.Session) -> WeatherData:
    """Fetch current weather and 5-day forecast from Open-Meteo."""
    lat, lon, city = resolve_location(cfg, session)
    params: dict[str, Any] = {
        "latitude": lat,
        "longitude": lon,
        "current": "temperature_2m,weather_code",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,sunrise,sunset,precipitation_probability_max,wind_speed_10m_max",
        "timezone": "auto",
        "forecast_days": 6,
    }
    if str(cfg.get("temp_unit", "C")).upper() == "F":
        params["temperature_unit"] = "fahrenheit"
    resp = session.get("https://api.open-meteo.com/v1/forecast", params=params, timeout=10)
    resp.raise_for_status()
    data = parse_open_meteo(resp.json(), city)
    data.lat = lat
    data.lon = lon
    return data


def parse_adsb_flights(
    payload: dict[str, Any],
    center_lat: float,
    center_lon: float,
    fetched_mono: float,
    limit: int = 6,
) -> list[AircraftState]:
    """Extract sorted airborne aircraft with callsigns from an ADSB.lol JSON payload."""
    cos_lat = max(0.1, math.cos(math.radians(center_lat)))
    found: list[tuple[float, AircraftState]] = []
    for ac in payload.get("ac") or []:
        alt = ac.get("alt_baro")
        lat = ac.get("lat")
        lon = ac.get("lon")
        callsign = str(ac.get("flight") or "").strip()
        if (
            not callsign
            or not isinstance(alt, (int, float))
            or alt < 1500
            or not isinstance(lat, (int, float))
            or not isinstance(lon, (int, float))
        ):
            continue
        gs = float(ac["gs"]) if isinstance(ac.get("gs"), (int, float)) else 260.0
        trk = float(ac["track"]) if isinstance(ac.get("track"), (int, float)) else 0.0
        ac_type = str(ac.get("t") or "").strip()
        dist = math.hypot((lat - center_lat) * 60.0, (lon - center_lon) * 60.0 * cos_lat)
        found.append((
            dist,
            AircraftState(
                callsign=callsign,
                ac_type=ac_type,
                lat=float(lat),
                lon=float(lon),
                alt_ft=int(alt),
                gs_kt=gs,
                track_deg=trk,
                fetched_mono=fetched_mono,
            ),
        ))
    found.sort(key=lambda item: item[0])
    return [item[1] for item in found[:limit]]


_FLIGHT_RADIUS_NM = 15.0


def fetch_overhead_flights(
    cfg: dict[str, Any],
    session: requests.Session,
    loc: tuple[float, float] | None = None,
) -> list[AircraftState]:
    """Fetch live overhead aircraft within visual range (15 NM) from ADSB.lol (no API key required)."""
    lat, lon = loc if loc is not None else resolve_location(cfg, session)[:2]
    resp = session.get(
        f"https://api.adsb.lol/v2/point/{lat:.4f}/{lon:.4f}/{int(_FLIGHT_RADIUS_NM)}",
        headers={"User-Agent": "immich-frame/1.0"},
        timeout=8,
    )
    resp.raise_for_status()
    return parse_adsb_flights(resp.json(), lat, lon, time_mod.monotonic())


def extract_asset_ids(payload: Any) -> list[str]:
    """Extract asset IDs from Immich /api/search/random response."""
    if not isinstance(payload, list):
        return []
    return [str(item["id"]) for item in payload if isinstance(item, dict) and "id" in item]


def extract_face_focal_point(asset_meta: Any) -> tuple[float, float] | None:
    """Compute average normalized (x, y) face center from Immich asset metadata."""
    if not isinstance(asset_meta, dict):
        return None
    xs: list[float] = []
    ys: list[float] = []
    for person in asset_meta.get("people") or []:
        if not isinstance(person, dict):
            continue
        for face in person.get("faces") or []:
            if not isinstance(face, dict):
                continue
            iw = face.get("imageWidth") or 0
            ih = face.get("imageHeight") or 0
            if iw <= 0 or ih <= 0:
                continue
            try:
                cx = ((float(face["boundingBoxX1"]) + float(face["boundingBoxX2"])) / 2.0) / float(iw)
                cy = ((float(face["boundingBoxY1"]) + float(face["boundingBoxY2"])) / 2.0) / float(ih)
            except (KeyError, TypeError, ValueError):
                continue
            xs.append(max(0.0, min(1.0, cx)))
            ys.append(max(0.0, min(1.0, cy)))
    if not xs:
        return None
    return sum(xs) / len(xs), sum(ys) / len(ys)


def extract_photo_caption(asset_meta: Any) -> str:
    """Build a short 'CITY • MONTH YEAR' caption from Immich asset exifInfo."""
    if not isinstance(asset_meta, dict):
        return ""
    exif = asset_meta.get("exifInfo") or {}
    if not isinstance(exif, dict):
        return ""
    parts: list[str] = []
    loc = str(exif.get("city") or exif.get("country") or "").strip()
    if loc:
        parts.append(loc.upper())
    dt_raw = str(exif.get("dateTimeOriginal") or "").strip()
    if len(dt_raw) >= 10:
        try:
            dt = datetime.strptime(dt_raw[:10], "%Y-%m-%d")
            parts.append(dt.strftime("%B %Y").upper())
        except ValueError:
            pass
    return " • ".join(parts)


def is_night_hours(now_time: dt_time, start_str: str, end_str: str) -> bool:
    """Return True if now_time falls inside [start_str, end_str) (supports midnight wrap)."""
    try:
        sh, sm = (int(p) for p in start_str.split(":"))
        eh, em = (int(p) for p in end_str.split(":"))
        start = dt_time(sh, sm)
        end = dt_time(eh, em)
    except Exception:
        return False
    if start == end:
        return False
    if start < end:
        return start <= now_time < end
    return now_time >= start or now_time < end


class ImmichClient:
    """Minimal Immich API client for random/album photos."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        favorites_only: bool = False,
        album_id: str = "",
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.favorites_only = favorites_only
        self.album_id = album_id.strip()
        self.session = requests.Session()
        self.session.headers.update({"x-api-key": api_key, "Accept": "application/json"})

    def fetch_random_ids(self, count: int = 50) -> list[str]:
        if self.album_id:
            resp = self.session.get(f"{self.base_url}/api/albums/{self.album_id}", timeout=15)
            resp.raise_for_status()
            ids = extract_asset_ids(resp.json().get("assets") or [])
            random.shuffle(ids)
            return ids

        body: dict[str, Any] = {"type": "IMAGE", "size": count}
        if self.favorites_only:
            body["isFavorite"] = True
        resp = self.session.post(
            f"{self.base_url}/api/search/random",
            json=body,
            timeout=15,
        )
        resp.raise_for_status()
        return extract_asset_ids(resp.json())

    def fetch_asset_context(self, asset_id: str) -> tuple[tuple[float, float] | None, str]:
        try:
            resp = self.session.get(f"{self.base_url}/api/assets/{asset_id}", timeout=8)
            resp.raise_for_status()
            meta = resp.json()
            return extract_face_focal_point(meta), extract_photo_caption(meta)
        except Exception:
            return None, ""

    def fetch_photo_bytes(self, asset_id: str) -> bytes:
        resp = self.session.get(
            f"{self.base_url}/api/assets/{asset_id}/thumbnail",
            params={"size": "preview"},
            timeout=20,
        )
        resp.raise_for_status()
        # Normalize EXIF orientation so portrait/rotated photos display upright.
        img = Image.open(io.BytesIO(resp.content))
        img = ImageOps.exif_transpose(img)
        if img.mode not in ("RGB", "RGBA"):
            img = img.convert("RGB")
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=92)
        return buf.getvalue()


def compute_crop_origin(
    scaled_w: int,
    scaled_h: int,
    target_w: int,
    target_h: int,
    focal_point: tuple[float, float] | None,
) -> tuple[int, int]:
    """Compute (x, y) crop origin using face focal point or upper-third bias."""
    fx, fy = focal_point if focal_point is not None else (0.5, 0.33)
    x = int(fx * scaled_w - target_w / 2.0)
    y = int(fy * scaled_h - target_h / 2.0)
    return max(0, min(scaled_w - target_w, x)), max(0, min(scaled_h - target_h, y))


@dataclass
class SkyState:
    phase: str
    top_rgb: tuple[int, int, int]
    mid_rgb: tuple[int, int, int]
    horizon_rgb: tuple[int, int, int]
    sun_pos: tuple[float, float] | None
    sun_alpha: float
    sun_warmth: float
    moon_pos: tuple[float, float] | None
    moon_alpha: float
    star_alpha: float


def _lerp_rgb(c1: tuple[int, int, int], c2: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    t = max(0.0, min(1.0, t))
    return (
        int(round(c1[0] + (c2[0] - c1[0]) * t)),
        int(round(c1[1] + (c2[1] - c1[1]) * t)),
        int(round(c1[2] + (c2[2] - c1[2]) * t)),
    )


def _time_to_minutes(t: dt_time) -> float:
    return t.hour * 60.0 + t.minute + t.second / 60.0


def compute_sky_state(
    now_local: datetime,
    weather: WeatherData | None = None,
    weather_kind: str = "sun",
    is_storm: bool = False,
) -> SkyState:
    """Compute smooth 6-phase sky palette (dawn..night) plus solar/lunar sky positions."""
    sunrise_m = _time_to_minutes(weather.sunrise) if (weather and weather.sunrise) else (6 * 60 + 15.0)
    sunset_m = _time_to_minutes(weather.sunset) if (weather and weather.sunset) else (18 * 60 + 15.0)
    day_len = max(240.0, sunset_m - sunrise_m)
    midday = 0.5 * (sunrise_m + sunset_m)
    now_m = _time_to_minutes(now_local.time()) % 1440.0

    keyframes: list[tuple[float, str, tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]]] = [
        (0.0, "night", (4, 8, 22), (9, 17, 40), (16, 28, 56)),
        (max(1.0, sunrise_m - 52.0), "night", (5, 10, 26), (12, 22, 48), (22, 36, 68)),
        (max(2.0, sunrise_m - 10.0), "dawn", (24, 34, 78), (116, 72, 108), (232, 128, 86)),
        (min(midday - 60.0, sunrise_m + 32.0), "morning", (34, 86, 162), (108, 152, 206), (228, 192, 144)),
        (sunrise_m + day_len * 0.22, "morning", (28, 92, 176), (84, 158, 222), (196, 206, 194)),
        (midday, "noon", (22, 88, 182), (72, 154, 222), (148, 196, 232)),
        (sunset_m - day_len * 0.22, "noon", (26, 88, 176), (84, 154, 218), (178, 198, 218)),
        (max(midday + 40.0, sunset_m - 48.0), "evening", (40, 70, 132), (152, 106, 106), (234, 144, 76)),
        (min(1436.0, sunset_m + 15.0), "dusk", (20, 28, 70), (84, 50, 98), (174, 80, 90)),
        (min(1438.0, sunset_m + 58.0), "night", (6, 11, 28), (12, 22, 48), (20, 34, 66)),
        (1440.0, "night", (4, 8, 22), (9, 17, 40), (16, 28, 56)),
    ]

    a, b = keyframes[0], keyframes[-1]
    for i in range(len(keyframes) - 1):
        if keyframes[i][0] <= now_m <= keyframes[i + 1][0]:
            a, b = keyframes[i], keyframes[i + 1]
            break
    span = max(1e-6, b[0] - a[0])
    f = (now_m - a[0]) / span
    phase = a[1] if f < 0.5 else b[1]
    top_rgb = _lerp_rgb(a[2], b[2], f)
    mid_rgb = _lerp_rgb(a[3], b[3], f)
    horizon_rgb = _lerp_rgb(a[4], b[4], f)

    is_dark_sky = phase == "night"
    if is_storm:
        wt = 0.52 if not is_dark_sky else 0.40
        target_t, target_m, target_h = ((6, 10, 20), (12, 18, 32), (18, 24, 40)) if is_dark_sky else ((36, 46, 62), (56, 68, 86), (76, 88, 106))
        top_rgb = _lerp_rgb(top_rgb, target_t, wt)
        mid_rgb = _lerp_rgb(mid_rgb, target_m, wt)
        horizon_rgb = _lerp_rgb(horizon_rgb, target_h, wt)
    elif weather_kind in ("rain", "cloud", "fog", "snow"):
        wt = 0.30 if not is_dark_sky else 0.22
        target_t, target_m, target_h = ((8, 13, 26), (14, 21, 40), (22, 30, 52)) if is_dark_sky else ((68, 86, 110), (102, 120, 144), (132, 146, 166))
        top_rgb = _lerp_rgb(top_rgb, target_t, wt)
        mid_rgb = _lerp_rgb(mid_rgb, target_m, wt)
        horizon_rgb = _lerp_rgb(horizon_rgb, target_h, wt)

    sun_pos: tuple[float, float] | None = None
    sun_alpha = 0.0
    sun_warmth = 0.0
    if sunrise_m - 26.0 <= now_m <= sunset_m + 26.0:
        u_day = max(0.0, min(1.0, (now_m - sunrise_m) / day_len))
        elev = math.sin(u_day * math.pi)
        sun_pos = (0.08 + 0.84 * u_day, 0.42 - 0.345 * elev)
        sun_warmth = min(1.0, max(0.0, (0.58 - elev) / 0.58))
        if now_m < sunrise_m:
            sun_alpha = max(0.0, (now_m - (sunrise_m - 26.0)) / 26.0)
        elif now_m > sunset_m:
            sun_alpha = max(0.0, ((sunset_m + 26.0) - now_m) / 26.0)
        else:
            sun_alpha = 1.0

    # Lunar arc across night + smooth 25m fade at dusk/dawn horizons (hidden through bright daytime).
    night_len = max(60.0, 1440.0 - day_len)
    since_set = (now_m - sunset_m) % 1440.0
    moon_pos: tuple[float, float] | None = None
    moon_alpha = 0.0
    if since_set <= night_len:
        u_moon = since_set / night_len
        moon_pos = (0.09 + 0.82 * u_moon, 0.38 - 0.305 * math.sin(u_moon * math.pi))
        moon_alpha = 0.72 + 0.28 * math.sin(u_moon * math.pi)
    elif sunset_m - 25.0 <= now_m < sunset_m:
        moon_pos = (0.09, 0.38)
        moon_alpha = max(0.0, (now_m - (sunset_m - 25.0)) / 25.0) * 0.72
    elif sunrise_m < now_m <= sunrise_m + 25.0:
        moon_pos = (0.91, 0.38)
        moon_alpha = max(0.0, ((sunrise_m + 25.0) - now_m) / 25.0) * 0.72

    if now_m < sunrise_m - 45.0 or now_m > sunset_m + 50.0:
        star_alpha = 1.0
    elif sunrise_m - 45.0 <= now_m <= sunrise_m + 5.0:
        star_alpha = max(0.0, 1.0 - (now_m - (sunrise_m - 45.0)) / 50.0)
    elif sunset_m - 5.0 <= now_m <= sunset_m + 50.0:
        star_alpha = max(0.0, (now_m - (sunset_m - 5.0)) / 55.0)
    else:
        star_alpha = 0.0

    return SkyState(
        phase=phase,
        top_rgb=top_rgb,
        mid_rgb=mid_rgb,
        horizon_rgb=horizon_rgb,
        sun_pos=sun_pos,
        sun_alpha=sun_alpha,
        sun_warmth=sun_warmth,
        moon_pos=moon_pos,
        moon_alpha=moon_alpha,
        star_alpha=star_alpha,
    )


def build_sky_backdrop(w: int, h: int, sky: SkyState) -> QtGui.QPixmap:
    """Render smooth time-of-day sky gradient (used behind portrait photos and for raindrop refraction)."""
    pix = QtGui.QPixmap(max(1, w), max(1, h))
    p = QtGui.QPainter(pix)
    p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
    grad = QtGui.QLinearGradient(0.0, 0.0, 0.0, float(h))
    grad.setColorAt(0.0, QtGui.QColor(*sky.top_rgb))
    grad.setColorAt(0.54, QtGui.QColor(*sky.mid_rgb))
    grad.setColorAt(1.0, QtGui.QColor(*sky.horizon_rgb))
    p.fillRect(0, 0, w, h, grad)

    if sky.sun_pos is not None and sky.sun_alpha > 0.05:
        sx, sy = sky.sun_pos[0] * w, sky.sun_pos[1] * h
        rad = max(w, h) * 0.58
        glow = QtGui.QRadialGradient(sx, sy, rad)
        warm_col = _lerp_rgb((255, 224, 158), (255, 148, 92), sky.sun_warmth)
        ga = int((42 + 65 * sky.sun_warmth) * sky.sun_alpha)
        glow.setColorAt(0.0, QtGui.QColor(*warm_col, ga))
        glow.setColorAt(0.5, QtGui.QColor(*warm_col, int(ga * 0.36)))
        glow.setColorAt(1.0, QtGui.QColor(*warm_col, 0))
        p.setPen(QtCore.Qt.PenStyle.NoPen)
        p.setBrush(glow)
        p.drawEllipse(QtCore.QPointF(sx, sy), rad, rad)
    p.end()
    return pix


@dataclass
class FramedPhoto:
    backdrop: QtGui.QPixmap
    fg: QtGui.QPixmap | None = None
    fg_pos: QtCore.QPoint | None = None
    refract: QtGui.QPixmap | None = None


def compose_frame_pixmap(
    pixmap: QtGui.QPixmap,
    target_size: QtCore.QSize,
    focal_point: tuple[float, float] | None = None,
) -> FramedPhoto:
    """Frame pixmap cleanly: blurred-backdrop + separate foreground for portrait, smart cover crop otherwise."""
    if pixmap.isNull() or target_size.isEmpty():
        return FramedPhoto(backdrop=pixmap)

    tw, th = target_size.width(), target_size.height()
    pw, ph = pixmap.width(), pixmap.height()
    photo_ratio = pw / max(1, ph)
    screen_ratio = tw / max(1, th)

    if photo_ratio < 1.0 and screen_ratio > 1.0:
        fg_raw = pixmap.scaled(
            int(tw * 0.86),
            int(th * 0.76),
            QtCore.Qt.AspectRatioMode.KeepAspectRatio,
            QtCore.Qt.TransformationMode.SmoothTransformation,
        )
        pad = 16
        fg_layer = QtGui.QPixmap(fg_raw.width() + pad * 2, fg_raw.height() + pad * 2)
        fg_layer.fill(QtCore.Qt.GlobalColor.transparent)
        fp = QtGui.QPainter(fg_layer)
        fp.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
        fp.setRenderHint(QtGui.QPainter.RenderHint.SmoothPixmapTransform, True)
        inner = QtCore.QRectF(pad, pad, fg_raw.width(), fg_raw.height())
        for expand, alpha in ((14, 24), (8, 40), (3, 55)):
            fp.setPen(QtCore.Qt.PenStyle.NoPen)
            fp.setBrush(QtGui.QColor(0, 0, 0, alpha))
            fp.drawRoundedRect(inner.adjusted(-expand, -expand + 4, expand, expand + 4), 18, 18)
        clip = QtGui.QPainterPath()
        clip.addRoundedRect(inner, 16, 16)
        fp.setClipPath(clip)
        fp.drawPixmap(pad, pad, fg_raw)
        fp.end()

        fx = (tw - fg_raw.width()) // 2 - pad
        fy = int(th * 0.535) - fg_raw.height() // 2 - pad
        stub = QtGui.QPixmap(2, 2)
        stub.fill(QtGui.QColor("#050914"))
        return FramedPhoto(backdrop=stub, fg=fg_layer, fg_pos=QtCore.QPoint(fx, fy))

    scaled = pixmap.scaled(
        target_size,
        QtCore.Qt.AspectRatioMode.KeepAspectRatioByExpanding,
        QtCore.Qt.TransformationMode.SmoothTransformation,
    )
    x, y = compute_crop_origin(scaled.width(), scaled.height(), tw, th, focal_point)
    return FramedPhoto(backdrop=scaled.copy(x, y, tw, th))


_EFFECT_SEEDS: list[tuple[float, float, float, float]] = [
    (
        random.Random(42 + i).random(),
        random.Random(142 + i).random(),
        0.7 + 0.6 * random.Random(242 + i).random(),
        0.5 + 0.5 * random.Random(342 + i).random(),
    )
    for i in range(220)
]

_CLOUD_CACHE: dict[tuple[int, int, bool], QtGui.QPixmap] = {}
_SUN_RAYS_CACHE: tuple[QtGui.QPixmap, QtGui.QPixmap] | None = None
_MOON_CACHE: dict[int, QtGui.QPixmap] = {}
_MOON_SURFACE: tuple[bytes, bytes] | None = None
_DROPLET_SPRITES: list[QtGui.QPixmap] | None = None

# Verified J2000 bright stars: (ra_hours, dec_deg, vmag, (r, g, b))
_BRIGHT_STARS: tuple[tuple[float, float, float, tuple[int, int, int]], ...] = (
    (6.7525, -16.716, -1.46, (208, 228, 255)),   # Sirius
    (6.3992, -52.696, -0.74, (245, 248, 255)),   # Canopus
    (14.6600, -60.836, -0.27, (255, 244, 224)),  # Rigil Kentaurus
    (14.2611, 19.183, -0.05, (255, 214, 165)),   # Arcturus
    (18.6156, 38.784, 0.03, (205, 226, 255)),    # Vega
    (5.2781, 45.998, 0.08, (255, 242, 208)),     # Capella
    (5.2422, -8.202, 0.12, (188, 216, 255)),     # Rigel
    (7.6550, 5.225, 0.34, (248, 248, 245)),      # Procyon
    (1.6286, -57.237, 0.45, (192, 220, 255)),    # Achernar
    (5.9194, 7.407, 0.50, (255, 194, 148)),      # Betelgeuse
    (14.0636, -60.373, 0.61, (190, 218, 255)),   # Hadar
    (19.8464, 8.868, 0.77, (235, 244, 255)),     # Altair
    (12.4433, -63.099, 0.77, (188, 216, 255)),   # Acrux
    (4.5986, 16.509, 0.85, (255, 204, 156)),     # Aldebaran
    (13.4200, -11.161, 0.98, (188, 216, 255)),   # Spica
    (16.4900, -26.432, 1.06, (255, 190, 145)),   # Antares
    (7.7553, 28.026, 1.14, (255, 224, 180)),     # Pollux
    (22.9608, -29.622, 1.17, (224, 238, 255)),   # Fomalhaut
    (20.6906, 45.280, 1.25, (238, 245, 255)),    # Deneb
    (12.7953, -59.689, 1.25, (188, 216, 255)),   # Mimosa
    (10.1395, 11.967, 1.36, (198, 222, 255)),    # Regulus
    (6.9772, -28.972, 1.50, (190, 218, 255)),    # Adhara
    (7.5767, 31.888, 1.58, (236, 244, 255)),     # Castor
    (17.5601, -37.104, 1.63, (190, 218, 255)),   # Shaula
    (12.5194, -57.113, 1.64, (255, 200, 152)),   # Gacrux
    (5.4189, 6.350, 1.64, (190, 218, 255)),      # Bellatrix
    (5.4383, 28.608, 1.65, (198, 222, 255)),     # Elnath
    (5.6036, -1.202, 1.69, (188, 216, 255)),     # Alnilam
    (5.6793, -1.943, 1.77, (188, 216, 255)),     # Alnitak
    (12.9005, 55.960, 1.77, (235, 244, 255)),    # Alioth
    (3.4054, 49.864, 1.79, (252, 246, 228)),     # Mirfak
    (18.4029, -34.385, 1.79, (218, 234, 255)),   # Kaus Australis
    (11.0621, 61.751, 1.79, (255, 226, 184)),    # Dubhe
    (13.7923, 49.313, 1.86, (194, 220, 255)),    # Alkaid
    (2.5303, 89.264, 1.98, (252, 246, 226)),     # Polaris
    (9.4598, -8.659, 1.99, (255, 210, 162)),     # Alphard
    (2.1196, 23.463, 2.01, (255, 222, 178)),     # Hamal
    (3.1361, 40.956, 2.09, (198, 222, 255)),     # Algol
    (11.8177, 14.572, 2.14, (236, 244, 255)),    # Denebola
    (5.5334, -0.299, 2.23, (188, 216, 255)),     # Mintaka
    (13.3988, 54.925, 2.23, (236, 244, 255)),    # Mizar
    (0.6751, 56.537, 2.24, (255, 222, 178)),     # Schedar
    (0.1530, 59.150, 2.28, (250, 246, 230)),     # Caph
    (11.0307, 56.383, 2.37, (236, 244, 255)),    # Merak
    (21.7364, 9.875, 2.38, (255, 216, 168)),     # Enif
    (11.8972, 53.695, 2.44, (236, 244, 255)),    # Phecda
    (23.0794, 15.205, 2.49, (220, 236, 255)),    # Markab
)


def project_visible_stars(
    lat: float,
    lon: float,
    now_utc: datetime,
    w: int,
    h: int,
) -> list[tuple[float, float, float, float, tuple[int, int, int]]]:
    """Project real catalog stars above the horizon at (lat, lon, now_utc) into (x, y, alt_deg, vmag, rgb)."""
    utc = now_utc if now_utc.tzinfo is not None else now_utc.replace(tzinfo=timezone.utc)
    days = (utc - datetime(2000, 1, 1, 12, 0, 0, tzinfo=timezone.utc)).total_seconds() / 86400.0
    gmst_deg = (280.46061837 + 360.98564736629 * days) % 360.0
    lst_deg = (gmst_deg + lon) % 360.0
    lat_r = math.radians(lat)
    cos_lat = max(1e-6, math.cos(lat_r))
    sky_rx, sky_ry = w * 0.47, h * 0.32
    cx, cy = w * 0.5, h * 0.35

    visible: list[tuple[float, float, float, float, tuple[int, int, int]]] = []
    for ra_h, dec_deg, vmag, rgb in _BRIGHT_STARS:
        ha = math.radians((lst_deg - ra_h * 15.0) % 360.0)
        dec_r = math.radians(dec_deg)
        sin_alt = math.sin(lat_r) * math.sin(dec_r) + cos_lat * math.cos(dec_r) * math.cos(ha)
        alt_deg = math.degrees(math.asin(max(-1.0, min(1.0, sin_alt))))
        if alt_deg <= 2.0:
            continue
        cos_alt = max(1e-6, math.cos(math.radians(alt_deg)))
        sin_az = -math.cos(dec_r) * math.sin(ha) / cos_alt
        cos_az = (math.sin(dec_r) - math.sin(lat_r) * sin_alt) / (cos_lat * cos_alt)
        zen_frac = (90.0 - alt_deg) / 90.0
        # Full-hemisphere sky dome fits all stars from zenith (alt=90) to horizon (alt=2) cleanly in upper sky
        sx = cx - sky_rx * zen_frac * sin_az
        sy = cy - sky_ry * zen_frac * cos_az
        visible.append((sx, sy, alt_deg, vmag, rgb))
    return visible


def shooting_star_state(epoch: int, w: int, h: int) -> tuple[float, float, float, float, float, float]:
    """Return deterministic-per-cycle random (x0, y0, dx, dy, delay_s, dur_s) for a meteor epoch."""
    rng = random.Random(epoch * 7919 + 104729)
    left_flank = rng.random() < 0.5
    x0 = w * (rng.uniform(0.06, 0.32) if left_flank else rng.uniform(0.66, 0.94))
    y0 = h * rng.uniform(0.04, 0.34)
    sign_x = 1.0 if (left_flank and rng.random() < 0.65) or (not left_flank and rng.random() < 0.35) else -1.0
    ang = math.radians(rng.uniform(22.0, 55.0))
    dist = max(w, h) * rng.uniform(0.12, 0.22)
    dx = sign_x * dist * math.cos(ang)
    dy = dist * math.sin(ang)
    return x0, y0, dx, dy, rng.uniform(0.5, 4.5), rng.uniform(0.55, 0.90)

_NEW_MOON_EPOCH = datetime(2000, 1, 6, 18, 14, tzinfo=timezone.utc)
_SYNODIC_MONTH = 29.53058867


def compute_moon_phase(now: datetime | None = None) -> float:
    """Return lunar phase in [0.0, 1.0): 0=New, 0.25=First Quarter, 0.5=Full, 0.75=Last Quarter."""
    dt = now or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.astimezone(timezone.utc)
    days = (dt - _NEW_MOON_EPOCH).total_seconds() / 86400.0
    return (days % _SYNODIC_MONTH) / _SYNODIC_MONTH


def _get_moon_surface(size: int = 220) -> tuple[bytes, bytes]:
    """Build deterministic lunar albedo (maria + highlands) and crater heightmap once."""
    global _MOON_SURFACE
    if _MOON_SURFACE is not None:
        return _MOON_SURFACE

    rng = random.Random(1969)
    # Multi-octave lunar terrain noise in C
    noise = Image.new("L", (size, size), 0)
    for gw, gh, w_f in ((6, 6, 0.45), (14, 14, 0.30), (32, 32, 0.17), (64, 64, 0.08)):
        patch = Image.new("L", (gw, gh))
        patch.putdata([int(rng.random() * 255) for _ in range(gw * gh)])
        noise = ImageChops.add(noise, patch.resize((size, size), Image.Resampling.BICUBIC).point(lambda v, wt=w_f: int(v * wt)))
    n_bytes = noise.tobytes()

    # Large basaltic maria basins (nx, ny, radius, darkness)
    maria = [
        (-0.28, -0.26, 0.36, 0.36),  # Mare Imbrium
        (0.14, -0.24, 0.28, 0.32),   # Mare Serenitatis
        (0.36, -0.02, 0.28, 0.34),   # Mare Tranquillitatis
        (-0.46, 0.08, 0.38, 0.32),   # Oceanus Procellarum
        (0.50, 0.24, 0.22, 0.28),    # Mare Fecunditatis
        (0.05, 0.06, 0.20, 0.20),    # Sinus Medii
    ]
    # Impact craters (nx, ny, radius, depth, bright_ejecta)
    craters: list[tuple[float, float, float, float, float]] = [
        (-0.18, 0.56, 0.095, 1.0, 0.25),   # Tycho-like bright southern crater
        (-0.34, 0.04, 0.085, 0.9, 0.16),   # Copernicus-like
        (-0.44, -0.10, 0.060, 0.7, 0.14),  # Kepler
        (0.24, 0.32, 0.075, 0.8, 0.08),
    ]
    for _ in range(28):
        ang = rng.uniform(0, 2 * math.pi)
        rad = rng.uniform(0.10, 0.82)
        craters.append((
            math.cos(ang) * rad,
            math.sin(ang) * rad,
            rng.uniform(0.025, 0.075),
            rng.uniform(0.45, 0.85),
            rng.uniform(0.02, 0.10),
        ))

    r = size * 0.45
    cx = cy = size / 2.0
    albedo = bytearray(size * size)
    height = bytearray(size * size)

    for y in range(size):
        ny = ((y + 0.5) - cy) / r
        row_off = y * size
        for x in range(size):
            nx = ((x + 0.5) - cx) / r
            idx = row_off + x
            nv = n_bytes[idx] / 255.0

            # Albedo: bright highlands darkened in basaltic maria basins
            alb = 0.86 + 0.16 * (nv - 0.5)
            for mx, my, mr, dark in maria:
                d = math.hypot((nx - mx) * 1.1, ny - my) / mr
                if d < 1.0:
                    w = (1.0 - d * d) ** 1.6
                    alb *= 1.0 - dark * w * (0.75 + 0.5 * nv)

            h_val = 0.5 + 0.14 * (nv - 0.5)
            for kx, ky, kr, kdep, kejecta in craters:
                d = math.hypot(nx - kx, ny - ky) / kr
                if d < 1.4:
                    if d < 0.78:
                        h_val -= 0.08 * kdep * (1.0 - (d / 0.78) ** 2)
                        alb -= 0.03 * kdep
                    elif d < 1.12:
                        rim = math.sin(math.pi * (d - 0.78) / 0.34)
                        h_val += 0.06 * kdep * rim
                        alb += kejecta * 0.45 * rim
                    else:
                        alb += kejecta * 0.28 * (1.4 - d) / 0.28

            albedo[idx] = int(max(45, min(255, alb * 255)))
            height[idx] = int(max(0, min(255, h_val * 255)))

    _MOON_SURFACE = (bytes(albedo), bytes(height))
    return _MOON_SURFACE


def _get_moon_pixmap(phase: float) -> QtGui.QPixmap:
    """Render a detailed 3D spherical moon sprite matching the exact lunar phase."""
    key = round(phase * 100) % 100
    cached = _MOON_CACHE.get(key)
    if cached is not None:
        return cached

    size = 220
    r = size * 0.45
    cx = cy = size / 2.0
    theta = (key / 100.0) * 2.0 * math.pi
    sx = math.sin(theta)
    sy = -0.14
    sz = -math.cos(theta)
    snorm = math.sqrt(sx * sx + sy * sy + sz * sz)
    sx, sy, sz = sx / snorm, sy / snorm, sz / snorm

    albedo, height = _get_moon_surface(size)
    rgba = bytearray(size * size * 4)
    bump = 0.0055
    for y in range(size):
        dy = (y + 0.5) - cy
        row_off = y * size
        ym = max(0, y - 1) * size
        yp = min(size - 1, y + 1) * size
        for x in range(size):
            dx = (x + 0.5) - cx
            dist = math.hypot(dx, dy)
            if dist > r + 1.0:
                continue
            edge = max(0.0, min(1.0, (r + 0.5 - dist) / 1.5))
            nx = max(-1.0, min(1.0, dx / r))
            ny = max(-1.0, min(1.0, dy / r))
            nz = math.sqrt(max(0.0, 1.0 - nx * nx - ny * ny))

            idx = row_off + x
            # Perturb surface normal with crater heightmap gradient for realistic terminator relief
            dhx = (height[row_off + min(size - 1, x + 1)] - height[row_off + max(0, x - 1)]) * bump
            dhy = (height[yp + x] - height[ym + x]) * bump
            pnx = nx - dhx
            pny = ny - dhy
            pnorm = math.sqrt(pnx * pnx + pny * pny + nz * nz)
            pnx, pny, pnz = pnx / pnorm, pny / pnorm, nz / pnorm

            dot = max(0.0, pnx * sx + pny * sy + pnz * sz)
            alb = albedo[idx] / 255.0
            # Moon lacks atmosphere so terminator is crisp, with gentle earthshine on dark limb
            lit = (0.045 + 0.955 * (dot ** 0.62)) * alb

            p = idx * 4
            rgba[p] = int(min(255, 250 * lit + 12 * (1.0 - dot)))
            rgba[p + 1] = int(min(255, 248 * lit + 18 * (1.0 - dot)))
            rgba[p + 2] = int(min(255, 244 * lit + 32 * (1.0 - dot)))
            rgba[p + 3] = int(255 * edge)

    qimg = QtGui.QImage(bytes(rgba), size, size, size * 4, QtGui.QImage.Format.Format_RGBA8888)
    pix = QtGui.QPixmap.fromImage(qimg)
    if len(_MOON_CACHE) > 8:
        _MOON_CACHE.clear()
    _MOON_CACHE[key] = pix
    return pix


def infer_weather_intensity(condition: str) -> str:
    """Infer 'light', 'heavy', or 'normal' intensity from a WMO condition label."""
    low = condition.lower()
    if "light" in low or low == "drizzle":
        return "light"
    if "heavy" in low or "dense" in low:
        return "heavy"
    return "normal"


def _billow_fbm(sw: int, sh: int, seed: int) -> Image.Image:
    """Fast C-backed Worley-like billowing fBm noise (rounded puffs, no sharp veins)."""
    rng = random.Random(seed)
    acc = Image.new("L", (sw, sh), 0)
    for gw, gh, weight in ((7, 4, 0.55), (15, 8, 0.30), (30, 15, 0.15)):
        patch = Image.new("L", (gw, gh))
        patch.putdata([int(rng.random() * 255) for _ in range(gw * gh)])
        up = patch.resize((sw, sh), Image.Resampling.BICUBIC)
        # Billow shaping: rounded bright domes with soft troughs (like Worley F1 inverted)
        billow = up.point(lambda v: 255 - abs(v - 128) * 2)
        acc = ImageChops.add(acc, billow.point(lambda v, w=weight: int(v * w)))
    return acc


def generate_cloud_sprite(seed: int, storm: bool = False) -> QtGui.QPixmap:
    """Procedurally generate a volumetric cloud using fBm density + 6-step Beer-Lambert light marching."""
    sw, sh = 280, 120
    out_w, out_h = 560, 240
    rng = random.Random(seed)

    # 1. Smooth volumetric envelope (broad cumulus dome + flat-ish base)
    env = Image.new("L", (sw, sh), 0)
    draw = ImageDraw.Draw(env)
    peak_x = rng.uniform(0.32, 0.68)
    for _ in range(rng.randint(8, 12)):
        rx = rng.uniform(0.11, 0.19)
        cx = rng.uniform(0.15 + rx, 0.85 - rx)
        dist = abs(cx - peak_x) / 0.45
        ry = rx * rng.uniform(0.80, 1.20)
        cy = rng.uniform(max(0.18 + ry, 0.28 + 0.22 * min(1.0, dist)), 0.72 - ry)
        draw.ellipse(
            (int((cx - rx) * sw), int((cy - ry) * sh), int((cx + rx) * sw), int((cy + ry) * sh)),
            fill=245,
        )
    base_y = rng.uniform(0.56, 0.63)
    draw.ellipse((int(0.15 * sw), int((base_y - 0.12) * sh), int(0.85 * sw), int((base_y + 0.11) * sh)), fill=235)
    env = env.filter(ImageFilter.GaussianBlur(radius=9))

    # 2. Erode edges gently with billowing fBm noise (keeps dense core solid, wispy billowing edges)
    fbm = _billow_fbm(sw, sh, seed + 503)
    erosion = fbm.point(lambda v: int(max(0, 220 - v) * 0.58))
    density = ImageChops.subtract(env.point(lambda v: min(255, int(v * 1.12))), erosion)
    density = density.filter(ImageFilter.GaussianBlur(radius=1.5))

    # 3. 6-step Beer-Lambert directional light march toward top-left sun (-0.45, -1.0)
    depth = Image.new("L", (sw, sh), 0)
    for step in range(1, 7):
        dx = -step * 2.0
        dy = -step * 4.2
        shifted = density.transform((sw, sh), Image.Transform.AFFINE, (1, 0, -dx, 0, 1, -dy))
        depth = ImageChops.add(depth, shifted.point(lambda v: v // 6))

    # Beer-Lambert transmittance + powder silver-lining LUT
    # Higher density * low depth => bright sunlit ridge; high depth => cool shadowed interior/base
    d_bytes = density.tobytes()
    z_bytes = depth.tobytes()
    if storm:
        shd = (58, 70, 92)
        lit = (196, 206, 224)
    else:
        shd = (146, 168, 202)
        lit = (255, 253, 248)

    rgba = bytearray(sw * sh * 4)
    for i in range(sw * sh):
        d = d_bytes[i]
        if d == 0:
            continue
        d_n = d / 255.0
        z_n = z_bytes[i] / 255.0
        beer = math.exp(-z_n * 2.65)
        powder = 1.0 - math.exp(-d_n * 3.8)
        scatter = min(1.0, beer * (0.55 + 0.65 * powder) + 0.18 * math.exp(-z_n * 1.2))
        p = i * 4
        rgba[p] = int(shd[0] + (lit[0] - shd[0]) * scatter)
        rgba[p + 1] = int(shd[1] + (lit[1] - shd[1]) * scatter)
        rgba[p + 2] = int(shd[2] + (lit[2] - shd[2]) * scatter)
        rgba[p + 3] = int(min(235, d * 0.92))

    vol_img = Image.frombytes("RGBA", (sw, sh), bytes(rgba)).resize((out_w, out_h), Image.Resampling.BICUBIC)
    qimg = QtGui.QImage(vol_img.tobytes("raw", "RGBA"), out_w, out_h, out_w * 4, QtGui.QImage.Format.Format_RGBA8888)
    return QtGui.QPixmap.fromImage(qimg)


def _get_cloud_for_slot(slot: int, cycle: int, storm: bool = False) -> QtGui.QPixmap:
    key = (slot, cycle, storm)
    pix = _CLOUD_CACHE.get(key)
    if pix is None:
        if len(_CLOUD_CACHE) > 24:
            _CLOUD_CACHE.clear()
        pix = generate_cloud_sprite(seed=1000 + slot * 97 + cycle * 13, storm=storm)
        _CLOUD_CACHE[key] = pix
    return pix


class _RainDrop:
    """Single window-glass water droplet with stick-slip momentum, splat spread, and wake lineage."""

    __slots__ = (
        "x",
        "y",
        "r",
        "spread_x",
        "spread_y",
        "momentum",
        "momentum_x",
        "last_spawn",
        "next_spawn",
        "parent",
        "is_new",
        "killed",
        "shrink",
        "variant",
    )

    def __init__(
        self,
        x: float,
        y: float,
        r: float,
        spread_x: float = 0.0,
        spread_y: float = 0.0,
        momentum: float = 0.0,
        momentum_x: float = 0.0,
        parent: "_RainDrop | None" = None,
        variant: int = 0,
    ) -> None:
        self.x = x
        self.y = y
        self.r = r
        self.spread_x = spread_x
        self.spread_y = spread_y
        self.momentum = momentum
        self.momentum_x = momentum_x
        self.last_spawn = 0.0
        self.next_spawn = 14.0
        self.parent = parent
        self.is_new = True
        self.killed = False
        self.shrink = 0.0
        self.variant = variant


class RainSimulation:
    """Codrops Raindrops-inspired window droplet physics: coalescence, wake shedding, and wiped mist."""

    def __init__(self, seed: int = 2026) -> None:
        self._rng = random.Random(seed)
        self.sim_w = 1920.0
        self.sim_h = 1080.0
        self.intensity = ""
        self.drops: list[_RainDrop] = []
        self.drizzle_img: QtGui.QImage | None = None
        self._drizzle_acc = 0.0
        self._fog_acc = 0.0
        self._last_t: float | None = None

    def _init_surface(self, sim_w: float, sim_h: float, intensity: str) -> None:
        self.sim_w = sim_w
        self.sim_h = sim_h
        self.intensity = intensity
        self.drops.clear()
        self._drizzle_acc = 0.0
        self._fog_acc = 0.0

        tw, th = max(128, int(round(sim_w * 0.5))), max(72, int(round(sim_h * 0.5)))
        img = QtGui.QImage(tw, th, QtGui.QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(QtGui.QColor(0, 0, 0, 0))
        sprites = _get_droplet_sprites()
        p = QtGui.QPainter(img)
        p.setRenderHint(QtGui.QPainter.RenderHint.SmoothPixmapTransform, True)
        p.setOpacity(0.76)
        spec_count = 180 if intensity == "light" else 340
        for _ in range(spec_count):
            sx = self._rng.uniform(0.0, tw)
            sy = self._rng.uniform(0.0, th)
            u = self._rng.random()
            sw = 3.2 + (u * u) * 5.4
            sh = sw * 1.125
            sp = sprites[self._rng.randint(0, len(sprites) - 1)]
            p.drawPixmap(QtCore.QRectF(sx - sw / 2, sy - sh / 2, sw, sh), sp, QtCore.QRectF(sp.rect()))
        p.end()
        self.drizzle_img = img

        # Warm-start so initial render already shows natural rolling drops and wiped tracks.
        for _ in range(65):
            self.step(1.0)

    def _params(self) -> tuple[float, float, int, float, int, float]:
        if self.intensity == "light":
            return (6.5, 22.0, 220, 0.28, 2, 14.0)
        if self.intensity == "heavy":
            return (9.0, 36.0, 440, 0.65, 5, 42.0)
        return (8.0, 31.0, 340, 0.45, 4, 26.0)

    def advance_to(self, w: int, h: int, t: float, intensity: str) -> None:
        sim_h = 1080.0
        sim_w = max(640.0, sim_h * w / max(1, h))
        reset_surface = (
            self.drizzle_img is None
            or intensity != self.intensity
            or abs(sim_w - self.sim_w) > 24.0
        )
        if reset_surface:
            self._init_surface(sim_w, sim_h, intensity)
            self._last_t = t
            return
        if self._last_t is None or t < self._last_t:
            self._last_t = t
            return
        elapsed = t - self._last_t
        self._last_t = t
        if elapsed > 2.5:
            for _ in range(25):
                self.step(1.0)
            return
        dt_30 = min(2.0, max(0.05, elapsed * 30.0))
        self.step(dt_30)

    def step(self, dt: float) -> None:
        min_r, max_r, max_drops, rain_chance, rain_limit, drizzle_rate = self._params()
        delta_r = max(1.0, max_r - min_r)
        area_mult = (self.sim_w * self.sim_h) / (1920.0 * 1080.0)
        rng = self._rng

        if self.drizzle_img is not None:
            tw, th = self.drizzle_img.width(), self.drizzle_img.height()
            sprites = _get_droplet_sprites()
            p = QtGui.QPainter(self.drizzle_img)
            p.setRenderHint(QtGui.QPainter.RenderHint.SmoothPixmapTransform, True)
            self._fog_acc += dt
            if self._fog_acc >= 8.0:
                self._fog_acc = 0.0
                p.setCompositionMode(QtGui.QPainter.CompositionMode.CompositionMode_DestinationOut)
                p.fillRect(0, 0, tw, th, QtGui.QColor(0, 0, 0, 4))
                p.setCompositionMode(QtGui.QPainter.CompositionMode.CompositionMode_SourceOver)
            self._drizzle_acc += drizzle_rate * dt * area_mult
            p.setOpacity(0.72)
            while self._drizzle_acc >= 1.0:
                self._drizzle_acc -= 1.0
                dx = rng.uniform(0.0, tw)
                dy = rng.uniform(0.0, th)
                u = rng.random()
                sw = 3.2 + (u * u) * 5.2
                sh = sw * 1.125
                sp = sprites[rng.randint(0, len(sprites) - 1)]
                p.drawPixmap(QtCore.QRectF(dx - sw / 2, dy - sh / 2, sw, sh), sp, QtCore.QRectF(sp.rect()))
            p.end()

        new_drops: list[_RainDrop] = []
        limit = max(1, int(math.ceil(rain_limit * dt * area_mult)))
        for _ in range(limit):
            if len(self.drops) + len(new_drops) >= max_drops:
                break
            if rng.random() > rain_chance * dt * area_mult:
                continue
            r = min_r + (rng.random() ** 3) * delta_r
            drop = _RainDrop(
                x=rng.uniform(0.0, self.sim_w),
                y=rng.uniform(-self.sim_h * 0.06, self.sim_h * 0.94),
                r=r,
                spread_x=1.5,
                spread_y=1.5,
                momentum=1.0 + 0.3 * (r - min_r) + rng.uniform(0.0, 0.5),
                variant=rng.randint(0, 3),
            )
            new_drops.append(drop)

        self.drops.sort(key=lambda d: d.y * self.sim_w + d.x)
        wipe_segments: list[tuple[float, float, float, float, float]] = []
        surviving: list[_RainDrop] = []
        n_drops = len(self.drops)

        for idx, d in enumerate(self.drops):
            if d.killed:
                continue
            slip_prob = max(0.0, (d.r - min_r * 0.85) * (0.11 / delta_r) * dt)
            if rng.random() <= slip_prob:
                d.momentum += rng.uniform(0.0, (d.r / max_r) * 4.2)

            if d.r <= min_r and rng.random() <= 0.05 * dt:
                d.shrink += 0.015
            d.r -= d.shrink * dt
            if d.r <= 1.4:
                d.killed = True
                continue

            if d.momentum > 0.15:
                d.last_spawn += d.momentum * dt
                if d.last_spawn > d.next_spawn and len(surviving) + len(new_drops) < max_drops:
                    trail = _RainDrop(
                        x=d.x + 0.1 * rng.uniform(-d.r, d.r),
                        y=d.y - 0.01 * d.r,
                        r=max(2.0, d.r * rng.uniform(0.20, 0.45)),
                        spread_y=min(1.6, 0.14 * d.momentum),
                        parent=d,
                        variant=rng.randint(0, 3),
                    )
                    new_drops.append(trail)
                    d.r *= 0.97 ** dt
                    d.last_spawn = 0.0
                    d.next_spawn = max(
                        4.0,
                        rng.uniform(min_r, max_r) - 2.0 * d.momentum + (max_r - d.r),
                    )

            d.spread_x *= 0.4 ** dt
            d.spread_y *= 0.7 ** dt

            prev_x, prev_y = d.x, d.y
            moved = d.momentum > 0.0
            if moved:
                d.y += d.momentum * dt
                d.x += d.momentum_x * dt
                if d.y > self.sim_h + d.r * 1.5:
                    d.killed = True
                    continue

            active_collision = moved or d.is_new
            d.is_new = False
            if active_collision:
                col_scale = 0.65 + d.momentum * 0.01 * dt
                end_idx = min(n_drops, idx + 64)
                for j in range(idx + 1, end_idx):
                    other = self.drops[j]
                    if (
                        other is d
                        or other.killed
                        or d.r <= other.r
                        or d.parent is other
                        or other.parent is d
                    ):
                        continue
                    dx = other.x - d.x
                    dy = other.y - d.y
                    if dx * dx + dy * dy < ((d.r + other.r) * col_scale) ** 2:
                        merged_r = min(max_r, math.sqrt(d.r * d.r + 0.8 * other.r * other.r))
                        d.r = merged_r
                        d.momentum_x += 0.1 * dx
                        d.spread_x = 0.0
                        d.spread_y = 0.0
                        other.killed = True
                        d.momentum = max(
                            other.momentum,
                            min(38.0, d.momentum + 0.04 * merged_r + 1.0),
                        )

            d.momentum = max(0.0, d.momentum - 0.1 * max(1.0, 0.5 * min_r - d.momentum) * dt)
            d.momentum_x *= 0.7 ** dt
            surviving.append(d)
            if moved and d.r >= 4.5:
                wipe_segments.append((prev_x, prev_y, d.x, d.y, d.r))

        if wipe_segments and self.drizzle_img is not None:
            p = QtGui.QPainter(self.drizzle_img)
            p.setCompositionMode(QtGui.QPainter.CompositionMode.CompositionMode_DestinationOut)
            p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
            for x0, y0, x1, y1, r in wipe_segments:
                pts = (QtCore.QPointF(x0 * 0.5, y0 * 0.5), QtCore.QPointF(x1 * 0.5, y1 * 0.5))
                outer_pen = QtGui.QPen(QtGui.QColor(0, 0, 0, 115), max(4.5, r * 0.72))
                outer_pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
                p.setPen(outer_pen)
                p.drawLine(*pts)
                inner_pen = QtGui.QPen(QtGui.QColor(0, 0, 0, 235), max(3.0, r * 0.44))
                inner_pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
                p.setPen(inner_pen)
                p.drawLine(*pts)
            p.end()

        surviving.extend(new_drops)
        self.drops = surviving[:max_drops]


def _get_droplet_sprites() -> list[QtGui.QPixmap]:
    """Pre-render subtle transparent glass-lens shading overlays + cast shadows for water beads."""
    global _DROPLET_SPRITES
    if _DROPLET_SPRITES is not None:
        return _DROPLET_SPRITES

    sprites: list[QtGui.QPixmap] = []
    # Slight round/bottom-heavy water bead variations (no sharp tails)
    variants = ((0.96, 0.08), (1.00, 0.05), (0.93, 0.10), (0.98, 0.03))
    sw, sh = 64, 72
    cx, cy = sw / 2.0, sh * 0.50
    rx0, ry0 = sw * 0.33, sh * 0.33

    for w_ratio, taper in variants:
        rgba = bytearray(sw * sh * 4)
        for y in range(sh):
            ny = ((y + 0.5) - cy) / ry0
            row_off = y * sw
            local_rx = rx0 * w_ratio * max(0.55, 0.96 + taper * ny)
            for x in range(sw):
                dx = (x + 0.5) - cx
                nx = dx / local_rx
                d2 = nx * nx + ny * ny
                p = (row_off + x) * 4

                # Soft dark contact shadow anchored right below the bead
                sh_ny = ny - 0.24
                sh_d2 = (nx * 0.96) ** 2 + sh_ny * sh_ny
                if d2 > 1.0 and sh_d2 < 1.32:
                    sh_a = max(0.0, 1.0 - math.sqrt(sh_d2) / 1.15)
                    rgba[p] = 2
                    rgba[p + 1] = 4
                    rgba[p + 2] = 10
                    rgba[p + 3] = int(145 * (sh_a ** 1.5))
                    continue

                if d2 > 1.04:
                    continue

                d = math.sqrt(d2)
                edge = max(0.0, min(1.0, (1.02 - d) / 0.07))
                nz = math.sqrt(max(0.0, 1.0 - min(1.0, d2)))

                # Transparent lens interior: subtle dark top meniscus, tight bottom internal caustic, tiny glint
                top_shade = max(0.0, -ny) * (0.35 + 0.65 * (d ** 1.4))
                rim_dark = max(0.0, (d - 0.78) / 0.24) * 0.55
                caustic = max(0.0, (ny - 0.22) / 0.78) * max(0.0, min(1.0, (d - 0.42) / 0.48))
                caustic = (caustic ** 1.35) * (1.0 - max(0.0, (d - 0.88) / 0.14))
                spec_dot = max(0.0, nx * (-0.34) + ny * (-0.38) + nz * 0.86)
                spec = (spec_dot ** 55) * 1.15

                r_col = min(255, int(6 + 205 * caustic + 255 * spec))
                g_col = min(255, int(10 + 220 * caustic + 255 * spec))
                b_col = min(255, int(16 + 240 * caustic + 255 * spec))
                alpha = min(255, int((14 + 105 * top_shade + 78 * rim_dark + 135 * caustic + 215 * spec) * edge))

                rgba[p] = r_col
                rgba[p + 1] = g_col
                rgba[p + 2] = b_col
                rgba[p + 3] = alpha

        qimg = QtGui.QImage(bytes(rgba), sw, sh, sw * 4, QtGui.QImage.Format.Format_RGBA8888)
        sprites.append(QtGui.QPixmap.fromImage(qimg))

    _DROPLET_SPRITES = sprites
    return sprites


def _get_sun_rays_sprites() -> tuple[QtGui.QPixmap, QtGui.QPixmap]:
    """Pre-render two soft Gaussian-blurred radial starburst sprites for dynamic rotating sun rays."""
    global _SUN_RAYS_CACHE
    if _SUN_RAYS_CACHE is not None:
        return _SUN_RAYS_CACHE
    size = 384
    cx = cy = size / 2.0
    outer_r = size * 0.48
    beam_sets = (
        ((0.15, 0.11, 210), (0.85, 0.09, 175), (1.70, 0.13, 195), (2.45, 0.08, 165), (3.30, 0.12, 190), (4.45, 0.10, 175), (5.35, 0.11, 185)),
        ((0.45, 0.10, 185), (1.25, 0.12, 165), (2.10, 0.09, 195), (2.95, 0.13, 160), (3.95, 0.10, 180), (4.95, 0.12, 170)),
    )
    out: list[QtGui.QPixmap] = []
    for beams in beam_sets:
        img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        for angle, spread, alpha in beams:
            p2 = (int(cx + math.cos(angle - spread) * outer_r), int(cy + math.sin(angle - spread) * outer_r))
            p3 = (int(cx + math.cos(angle + spread) * outer_r), int(cy + math.sin(angle + spread) * outer_r))
            draw.polygon([(cx, cy), p2, p3], fill=(255, 242, 204, alpha))
        blurred = img.filter(ImageFilter.GaussianBlur(radius=14))
        qimg = QtGui.QImage(blurred.tobytes("raw", "RGBA"), size, size, size * 4, QtGui.QImage.Format.Format_RGBA8888)
        pix = QtGui.QPixmap.fromImage(qimg)
        mp = QtGui.QPainter(pix)
        mp.setCompositionMode(QtGui.QPainter.CompositionMode.CompositionMode_DestinationIn)
        fade = QtGui.QRadialGradient(cx, cy, outer_r)
        fade.setColorAt(0.0, QtGui.QColor(0, 0, 0, 255))
        fade.setColorAt(0.45, QtGui.QColor(0, 0, 0, 145))
        fade.setColorAt(1.0, QtGui.QColor(0, 0, 0, 0))
        mp.fillRect(0, 0, size, size, fade)
        mp.end()
        out.append(pix)
    _SUN_RAYS_CACHE = (out[0], out[1])
    return _SUN_RAYS_CACHE


def draw_weather_effects(
    painter: QtGui.QPainter,
    w: int,
    h: int,
    kind: str,
    is_night: bool,
    t: float,
    intensity: str = "normal",
    backdrop: QtGui.QPixmap | None = None,
    location: tuple[float, float] | None = None,
    now_utc: datetime | None = None,
    flights: list[AircraftState] | None = None,
    rain_sim: RainSimulation | None = None,
    sky_state: SkyState | None = None,
) -> None:
    """Draw generative, layered atmospheric weather effects behind the photo."""
    painter.save()
    painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QtGui.QPainter.RenderHint.SmoothPixmapTransform, True)
    scale_h = h / 1080.0
    if sky_state is not None:
        sky = sky_state
    else:
        fallback_t = datetime(2026, 1, 1, 0, 15) if is_night else datetime(2026, 1, 1, 8, 30)
        sky = compute_sky_state(fallback_t, weather_kind=kind, is_storm=(kind == "storm"))

    def draw_soft_orb(cx: float, cy: float, r: float, color: QtGui.QColor) -> None:
        g = QtGui.QRadialGradient(cx, cy, r)
        g.setColorAt(0.0, color)
        g.setColorAt(0.5, QtGui.QColor(color.red(), color.green(), color.blue(), int(color.alpha() * 0.42)))
        g.setColorAt(1.0, QtGui.QColor(color.red(), color.green(), color.blue(), 0))
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(g)
        painter.drawEllipse(QtCore.QPointF(cx, cy), r, r)

    def draw_sun_glow(strength: float = 1.0) -> None:
        if sky.sun_pos is None or sky.sun_alpha <= 0.02:
            return
        eff = strength * sky.sun_alpha
        pulse = 0.90 + 0.10 * math.sin(t * 0.55)
        sx, sy = sky.sun_pos[0] * w, sky.sun_pos[1] * h
        core_col = _lerp_rgb((255, 244, 198), (255, 168, 98), sky.sun_warmth)
        halo_col = _lerp_rgb((255, 224, 148), (255, 138, 84), sky.sun_warmth)

        # Wide atmospheric corona + counter-rotating dynamic crepuscular light shafts anchored at live sun
        draw_soft_orb(sx, sy, max(w, h) * 0.44, QtGui.QColor(*halo_col, int(92 * pulse * eff)))
        sp_a, sp_b = _get_sun_rays_sprites()
        ray_span = max(w, h) * 0.92
        for sp, rot_deg, r_op in ((sp_a, t * 1.35, 0.72), (sp_b, -t * 0.90 + 24.0, 0.56)):
            painter.save()
            painter.setCompositionMode(QtGui.QPainter.CompositionMode.CompositionMode_Plus)
            painter.setOpacity(r_op * pulse * eff)
            painter.translate(sx, sy)
            painter.rotate(rot_deg)
            painter.drawPixmap(
                QtCore.QRectF(-ray_span / 2, -ray_span / 2, ray_span, ray_span),
                sp,
                QtCore.QRectF(sp.rect()),
            )
            painter.restore()

        # Luminous solar disc & subtle lens bokeh toward screen center
        sun_r = 26.0 * scale_h
        draw_soft_orb(sx, sy, sun_r * 3.8, QtGui.QColor(*core_col, int(155 * pulse * eff)))
        draw_soft_orb(sx, sy, sun_r, QtGui.QColor(255, 250, 232, int(235 * eff)))
        for dist, r, alpha in ((0.22, 36, 22), (0.36, 22, 26), (0.48, 52, 14)):
            bx = sx + (w * 0.5 - sx) * dist
            by = sy + (h * 0.52 - sy) * dist
            draw_soft_orb(bx, by, r * scale_h, QtGui.QColor(*core_col, int(alpha * pulse * eff)))

    def draw_moon(opacity: float = 1.0) -> None:
        if sky.moon_pos is None or sky.moon_alpha <= 0.04:
            return
        eff_op = opacity * sky.moon_alpha
        phase = compute_moon_phase(now_utc)
        illum_frac = 0.5 * (1.0 - math.cos(phase * 2.0 * math.pi))
        mx, my = sky.moon_pos[0] * w, sky.moon_pos[1] * h
        draw_soft_orb(
            mx,
            my,
            max(w, h) * (0.11 + 0.14 * illum_frac),
            QtGui.QColor(185, 212, 255, int((24 + 44 * illum_frac) * eff_op)),
        )
        moon_d = 112.0 * scale_h
        moon_pix = _get_moon_pixmap(phase)
        painter.save()
        painter.setOpacity(eff_op)
        painter.drawPixmap(int(mx - moon_d / 2), int(my - moon_d / 2), int(moon_d), int(moon_d), moon_pix)
        painter.restore()

    def draw_stars(count: int = 85, opacity: float = 1.0) -> None:
        eff_op = opacity * sky.star_alpha
        if eff_op <= 0.03:
            return
        sky_top = QtGui.QLinearGradient(0, 0, 0, h * 0.52)
        sky_top.setColorAt(0.0, QtGui.QColor(5, 10, 28, int(70 * eff_op)))
        sky_top.setColorAt(1.0, QtGui.QColor(5, 10, 28, 0))
        painter.fillRect(0, 0, w, int(h * 0.52), sky_top)

        # Faint ambient background starfield (keeps sky lush beyond top-magnitude catalog)
        faint_n = max(16, count // 2)
        for idx, (u, v, speed, sz) in enumerate(_EFFECT_SEEDS[:faint_n]):
            twinkle = 0.35 + 0.65 * (0.5 + 0.5 * math.sin(t * (1.1 + speed * 1.8) + u * 23.0))
            sx, sy = u * w, v * h * 0.66
            r = (0.7 + 0.75 * sz) * scale_h
            alpha = int(125 * twinkle * eff_op)
            painter.setPen(QtCore.Qt.PenStyle.NoPen)
            painter.setBrush(QtGui.QColor(228, 236, 255, alpha))
            painter.drawEllipse(QtCore.QPointF(sx, sy), r, r)

        # Actual sky stars currently above the horizon for the user's (lat, lon)
        if location is not None:
            utc_t = now_utc or datetime.now(timezone.utc)
            real_stars = project_visible_stars(location[0], location[1], utc_t, w, h)
            max_real = max(12, count)
            for idx, (sx, sy, alt_deg, vmag, rgb) in enumerate(real_stars[:max_real]):
                mag_w = max(0.28, min(1.35, (2.7 - vmag) / 2.6))
                extinct = 0.45 + 0.55 * min(1.0, alt_deg / 30.0)
                twinkle = 0.55 + 0.45 * math.sin(t * (1.3 + (idx % 5) * 0.45) + sx * 0.03)
                r = (1.1 + 1.55 * mag_w) * scale_h
                alpha = int(min(250, 240 * min(1.0, 0.45 + 0.55 * mag_w) * extinct * twinkle * eff_op))
                col = QtGui.QColor(rgb[0], rgb[1], rgb[2], alpha)
                if vmag <= 1.25:
                    draw_soft_orb(sx, sy, r * 3.4, QtGui.QColor(rgb[0], rgb[1], rgb[2], int(alpha * 0.42)))
                painter.setPen(QtCore.Qt.PenStyle.NoPen)
                painter.setBrush(col)
                painter.drawEllipse(QtCore.QPointF(sx, sy), r, r)
                if vmag <= 0.85 and eff_op > 0.6:
                    arm = (6.0 + 4.0 * mag_w) * scale_h * (0.75 + 0.25 * twinkle)
                    painter.setPen(QtGui.QPen(QtGui.QColor(rgb[0], rgb[1], rgb[2], int(alpha * 0.72)), 1.05 * scale_h))
                    painter.drawLine(QtCore.QPointF(sx - arm, sy), QtCore.QPointF(sx + arm, sy))
                    painter.drawLine(QtCore.QPointF(sx, sy - arm), QtCore.QPointF(sx, sy + arm))

        if eff_op > 0.7:
            period = 9.0
            epoch = int(t // period)
            local_t = t - epoch * period
            x0, y0, dx, dy, delay_s, dur_s = shooting_star_state(epoch, w, h)
            if delay_s <= local_t < delay_s + dur_s:
                p = (local_t - delay_s) / dur_s
                hx = x0 + dx * p
                hy = y0 + dy * p
                tail_len = 85.0 * scale_h
                vec_len = max(1.0, math.hypot(dx, dy))
                tx = hx - (dx / vec_len) * tail_len
                ty = hy - (dy / vec_len) * tail_len
                alpha = int(230 * math.sin(p * math.pi))
                grad = QtGui.QLinearGradient(hx, hy, tx, ty)
                grad.setColorAt(0.0, QtGui.QColor(255, 252, 245, alpha))
                grad.setColorAt(1.0, QtGui.QColor(210, 232, 255, 0))
                pen = QtGui.QPen(QtGui.QBrush(grad), 2.1 * scale_h)
                pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
                painter.setPen(pen)
                painter.drawLine(QtCore.QPointF(hx, hy), QtCore.QPointF(tx, ty))

    def draw_clouds(density: str = "full", storm: bool = False, layer: str = "all") -> None:
        span_mult = 1.0
        if density == "occasional":
            # Sparse high/mid wisps gliding across upper sky so clear days/nights still see occasional occlusion.
            slots = (
                (0.08, -0.01, 0.34, 9.5, 0.44),
                (0.45, 0.04, 0.30, 12.0, 0.38),
                (0.78, 0.01, 0.36, 7.5, 0.42),
            )
            haze_alpha = 0
            span_mult = 2.2
        elif density == "partly":
            slots = (
                (0.10, 0.02, 0.36, 10.0, 0.62),
                (0.42, 0.08, 0.34, 14.0, 0.68),
                (0.72, 0.01, 0.32, 8.5, 0.52),
            )
            haze_alpha = 14
        elif density == "light":
            slots = (
                (0.04, -0.02, 0.54, 8.0, 0.36),
                (0.38, 0.02, 0.48, 12.0, 0.46),
                (0.74, 0.06, 0.50, 14.0, 0.42),
            )
            haze_alpha = 24
        else:
            # Rich 3-layer overcast sky
            slots = (
                (0.00, -0.08, 0.68, 5.5, 0.44),
                (0.33, -0.05, 0.72, 6.8, 0.48),
                (0.68, -0.07, 0.66, 6.0, 0.42),
                (0.10, 0.01, 0.52, 11.5, 0.62),
                (0.48, 0.04, 0.56, 13.0, 0.66),
                (0.82, 0.02, 0.50, 10.5, 0.56),
                (0.22, 0.12, 0.44, 17.5, 0.64),
                (0.60, 0.14, 0.46, 20.0, 0.68),
                (0.92, 0.11, 0.42, 16.0, 0.58),
            )
            haze_alpha = 48 if storm else 40

        if layer != "front" and haze_alpha > 0:
            top_haze = QtGui.QLinearGradient(0, 0, 0, h * 0.46)
            if storm:
                haze_col = QtGui.QColor(110, 124, 150, haze_alpha)
            elif is_night:
                haze_col = QtGui.QColor(14, 24, 52, min(90, haze_alpha + 42))
            else:
                haze_col = QtGui.QColor(210, 225, 245, haze_alpha)
            top_haze.setColorAt(0.0, haze_col)
            top_haze.setColorAt(1.0, QtGui.QColor(haze_col.red(), haze_col.green(), haze_col.blue(), 0))
            painter.fillRect(0, 0, w, int(h * 0.46), top_haze)

        split_idx = max(1, (len(slots) * 2) // 3)
        for slot, (sx, yf, wf, spd, op) in enumerate(slots):
            if layer == "back" and slot >= split_idx:
                continue
            if layer == "front" and slot < split_idx:
                continue
            cw = int(w * wf)
            ch = int(cw * (240.0 / 560.0))
            span = (w + cw + 160) * span_mult
            total = sx * span + t * spd
            cycle = int(total // span)
            cx = int((total % span) - cw - 80)
            cy = int(h * yf + math.sin(t * 0.22 + slot) * 4.0)
            sp = _get_cloud_for_slot(slot, cycle, storm=(storm or is_night))
            painter.save()
            painter.setOpacity(op * (0.76 if is_night and not storm else 1.0))
            painter.drawPixmap(cx, cy, cw, ch, sp)
            painter.restore()

    def draw_planes(opacity: float = 1.0) -> None:
        if not flights or location is None:
            return
        obs_lat, obs_lon = location
        cos_lat = max(0.1, math.cos(math.radians(obs_lat)))
        for idx, ac in enumerate(flights):
            dt_s = max(0.0, min(45.0, t - ac.fetched_mono))
            move_nm = ac.gs_kt * (dt_s / 3600.0)
            trk_r = math.radians(ac.track_deg)
            d_north = (ac.lat - obs_lat) * 60.0 + move_nm * math.cos(trk_r)
            d_east = (ac.lon - obs_lon) * 60.0 * cos_lat + move_nm * math.sin(trk_r)
            px = w * 0.5 + (d_east / _FLIGHT_RADIUS_NM) * (w * 0.46)
            py = h * 0.34 - (d_north / _FLIGHT_RADIUS_NM) * (h * 0.31)
            if not (-30.0 <= px <= w + 30.0 and -30.0 <= py <= h * 0.72):
                continue

            # Wispy expanding ice-crystal contrails: tight pinch near nozzles -> turbulent diffused wake
            trail_len = (175.0 if ac.alt_ft >= 15000 else 105.0) * scale_h
            bx, by = -math.sin(trk_r), math.cos(trk_r)
            perp_x, perp_y = math.cos(trk_r), math.sin(trk_r)
            base_c = (210, 226, 248) if is_night else (255, 255, 255)
            core_a = int((95 if is_night else 145) * opacity)
            painter.save()
            for eng_sign in (-1.0, 1.0):
                side = eng_sign * 2.4 * scale_h
                sx = px + perp_x * side + bx * 4.5 * scale_h
                sy = py + perp_y * side + by * 4.5 * scale_h
                # Tight hot-exhaust core over first 28% of trail
                cx_end = sx + bx * trail_len * 0.28
                cy_end = sy + by * trail_len * 0.28
                cg = QtGui.QLinearGradient(sx, sy, cx_end, cy_end)
                cg.setColorAt(0.0, QtGui.QColor(*base_c, core_a))
                cg.setColorAt(1.0, QtGui.QColor(*base_c, 0))
                cp = QtGui.QPen(QtGui.QBrush(cg), max(0.9, 1.4 * scale_h))
                cp.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
                painter.setPen(cp)
                painter.drawLine(QtCore.QPointF(sx, sy), QtCore.QPointF(cx_end, cy_end))

                # Seamless expanding wispy vapor plume drifting downwind with wake-vortex spread
                for k in range(24):
                    frac = (k + 0.5) / 24.0
                    drift = (
                        math.sin(frac * 8.5 + t * 0.45 + idx * 1.9 + eng_sign * 0.7)
                        * (frac ** 1.35)
                        * 5.5
                        * scale_h
                    )
                    spread = side * (1.0 + 1.45 * frac) + drift
                    wx = px + perp_x * spread + bx * (4.5 * scale_h + trail_len * frac)
                    wy = py + perp_y * spread + by * (4.5 * scale_h + trail_len * frac)
                    wr = (3.2 + 7.2 * (frac ** 0.85)) * scale_h
                    wa = int((28 if is_night else 44) * ((1.0 - frac) ** 1.65) * opacity)
                    if wa > 1:
                        draw_soft_orb(wx, wy, wr, QtGui.QColor(*base_c, wa))

            # Distant swept-wing airframe: dark moonlit fuselage at night, sunlit silver by day
            painter.translate(px, py)
            painter.rotate(ac.track_deg)
            ps = 8.2 * scale_h
            jet = QtGui.QPolygonF([
                QtCore.QPointF(0.0, -ps),
                QtCore.QPointF(ps * 0.16, -ps * 0.25),
                QtCore.QPointF(ps * 0.95, ps * 0.25),
                QtCore.QPointF(ps * 0.95, ps * 0.42),
                QtCore.QPointF(ps * 0.16, ps * 0.20),
                QtCore.QPointF(ps * 0.12, ps * 0.72),
                QtCore.QPointF(ps * 0.42, ps * 0.92),
                QtCore.QPointF(0.0, ps * 0.80),
                QtCore.QPointF(-ps * 0.42, ps * 0.92),
                QtCore.QPointF(-ps * 0.12, ps * 0.72),
                QtCore.QPointF(-ps * 0.16, ps * 0.20),
                QtCore.QPointF(-ps * 0.95, ps * 0.42),
                QtCore.QPointF(-ps * 0.95, ps * 0.25),
                QtCore.QPointF(-ps * 0.16, -ps * 0.25),
            ])
            painter.setPen(QtCore.Qt.PenStyle.NoPen)
            body_col = QtGui.QColor(96, 112, 138, int(215 * opacity)) if is_night else QtGui.QColor(242, 246, 252, int(230 * opacity))
            painter.setBrush(body_col)
            painter.drawPolygon(jet)

            if is_night:
                # Atmospheric light blooms: wingtip red/green nav, double-flash white strobes, ~1Hz red beacon
                nr = max(2.2, 4.2 * scale_h)
                draw_soft_orb(-ps * 0.92, ps * 0.34, nr, QtGui.QColor(255, 72, 62, int(210 * opacity)))
                draw_soft_orb(ps * 0.92, ps * 0.34, nr, QtGui.QColor(52, 215, 96, int(210 * opacity)))
                beacon = max(0.0, math.sin(t * 6.2 + idx * 1.7)) ** 4
                if beacon > 0.08:
                    draw_soft_orb(0.0, ps * 0.22, nr * 1.25, QtGui.QColor(255, 65, 50, int(235 * beacon * opacity)))
                st_ph = (t * 0.85 + idx * 0.37) % 1.0
                if st_ph < 0.06 or 0.13 <= st_ph < 0.19:
                    draw_soft_orb(-ps * 0.92, ps * 0.34, nr * 1.6, QtGui.QColor(255, 255, 255, int(245 * opacity)))
                    draw_soft_orb(ps * 0.92, ps * 0.34, nr * 1.6, QtGui.QColor(255, 255, 255, int(245 * opacity)))
            painter.restore()

    if kind in ("rain", "storm"):
        is_storm = kind == "storm"
        sky_alpha = 85 if is_storm else (32 if intensity == "light" else 56 if intensity == "normal" else 76)
        sky = QtGui.QLinearGradient(0, 0, 0, h * 0.48)
        sky.setColorAt(0.0, QtGui.QColor(14, 22, 38, sky_alpha))
        sky.setColorAt(1.0, QtGui.QColor(14, 22, 38, 0))
        painter.fillRect(0, 0, w, int(h * 0.48), sky)

        if is_storm:
            draw_clouds(density="full", storm=True)
            flash = max(0.0, math.sin(t * 1.7) * math.sin(t * 7.3) - 0.88) / 0.12
            if flash > 0.0:
                draw_soft_orb(w * 0.75, h * 0.12, max(w, h) * 0.55, QtGui.QColor(215, 232, 255, int(105 * flash)))
        elif intensity == "heavy":
            draw_clouds(density="full", storm=True)
        elif intensity == "normal":
            draw_clouds(density="light", storm=False)

        drop_count = 190 if is_storm else (65 if intensity == "light" else 135 if intensity == "normal" else 215)
        spd_mult = 1.25 if (is_storm or intensity == "heavy") else (0.72 if intensity == "light" else 1.0)
        len_mult = 0.72 if intensity == "light" else (1.20 if (is_storm or intensity == "heavy") else 1.0)
        for idx, (u, v, speed, sz) in enumerate(_EFFECT_SEEDS[:drop_count]):
            layer = idx % 3
            spd = (0.48, 0.76, 1.12)[layer] * speed * spd_mult
            y = ((v + t * spd) % 1.16 - 0.10) * h
            x = ((u - t * 0.12 * spd) % 1.10 - 0.05) * w
            length = (16.0 + layer * 14.0 + 18.0 * sz) * scale_h * len_mult
            x2, y2 = x - length * 0.16, y + length
            alpha = int(((34, 62, 95) if intensity == "light" else (48, 84, 130))[layer] + 25 * sz)
            grad = QtGui.QLinearGradient(x, y, x2, y2)
            grad.setColorAt(0.0, QtGui.QColor(200, 224, 252, 0))
            grad.setColorAt(0.75, QtGui.QColor(210, 232, 255, int(alpha * 0.75)))
            grad.setColorAt(1.0, QtGui.QColor(228, 242, 255, alpha))
            pen = QtGui.QPen(QtGui.QBrush(grad), (0.8, 1.2, 1.7)[layer] * scale_h)
            pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            painter.drawLine(QtCore.QPointF(x, y), QtCore.QPointF(x2, y2))

        # Window condensation + Codrops Raindrops physics (coalescence, wake shedding, wiped tracks)
        sim = rain_sim if rain_sim is not None else RainSimulation()
        eff_intensity = "heavy" if is_storm else intensity
        sim.advance_to(w, h, t, eff_intensity)

        drop_sprites = _get_droplet_sprites()
        painter.save()
        painter.setRenderHint(QtGui.QPainter.RenderHint.SmoothPixmapTransform, True)
        base_op = painter.opacity()

        if sim.drizzle_img is not None:
            painter.setOpacity(base_op * (0.48 if is_night else 0.85))
            painter.drawImage(QtCore.QRectF(0, 0, w, h), sim.drizzle_img, QtCore.QRectF(sim.drizzle_img.rect()))

        ref_brush = QtGui.QBrush(backdrop) if (backdrop is not None and not backdrop.isNull()) else None

        def draw_water_bead(cx: float, cy: float, dw: float, dh: float, variant_idx: int, op: float = 1.0) -> None:
            painter.setOpacity(base_op * op)
            lens_w, lens_h = dw * 0.64, dh * 0.64
            if ref_brush is not None and lens_w >= 4.5:
                xf = QtGui.QTransform()
                xf.translate(cx, cy)
                xf.scale(-0.24, -0.24)
                xf.translate(-cx, -cy)
                ref_brush.setTransform(xf)
                painter.setPen(QtCore.Qt.PenStyle.NoPen)
                painter.setBrush(ref_brush)
                lens_rect = QtCore.QRectF(cx - lens_w / 2, cy - lens_h / 2, lens_w, lens_h)
                painter.drawEllipse(lens_rect)
            sp = drop_sprites[variant_idx % len(drop_sprites)]
            painter.drawPixmap(QtCore.QRectF(cx - dw / 2, cy - dh / 2, dw, dh), sp, QtCore.QRectF(sp.rect()))

        for d in sim.drops:
            dw = d.r * 1.9 * (d.spread_x + 1.0) * scale_h
            dh = d.r * 2.4 * (d.spread_y + 1.0) * scale_h
            op = min(1.0, max(0.0, (d.r - 1.4) / 3.8))
            draw_water_bead(d.x * scale_h, d.y * scale_h, dw, dh, d.variant, op=op)
        painter.restore()
    elif kind == "snow":
        flake_count = 48 if intensity == "light" else (95 if intensity == "normal" else 160)
        if intensity == "heavy":
            draw_clouds(density="light", storm=False)
        for idx, (u, v, speed, sz) in enumerate(_EFFECT_SEEDS[:flake_count]):
            layer = idx % 3
            spd = (0.04, 0.075, 0.12)[layer] * speed * (1.2 if intensity == "heavy" else 1.0)
            y = ((v + t * spd) % 1.10 - 0.05) * h
            sway = (0.015 + 0.014 * layer) * math.sin(t * (0.85 + 0.3 * layer) + v * 14.0)
            x = ((u + sway) % 1.06 - 0.03) * w
            r = (2.4, 4.6, 9.0)[layer] * (0.75 + 0.5 * sz) * scale_h
            alpha = (110, 155, 95)[layer]
            draw_soft_orb(x, y, r, QtGui.QColor(246, 250, 255, alpha))
    elif kind == "fog":
        # Low-lying, wide drifting atmospheric mist bands across upper & lower sky
        veil = QtGui.QLinearGradient(0, 0, 0, h)
        veil.setColorAt(0.0, QtGui.QColor(200, 212, 228, 42))
        veil.setColorAt(0.5, QtGui.QColor(200, 212, 228, 22))
        veil.setColorAt(1.0, QtGui.QColor(200, 212, 228, 52))
        painter.fillRect(0, 0, w, h, veil)
        for i in range(6):
            u, v, speed, sz = _EFFECT_SEEDS[i]
            cx = ((u + t * 0.012 * speed) % 1.5 - 0.25) * w
            cy = (0.14 + 0.72 * v) * h
            rx = w * (0.42 + 0.18 * sz)
            ry = h * (0.11 + 0.06 * sz)
            g = QtGui.QRadialGradient(0.0, 0.0, rx)
            g.setColorAt(0.0, QtGui.QColor(224, 234, 246, 54))
            g.setColorAt(0.5, QtGui.QColor(224, 234, 246, 24))
            g.setColorAt(1.0, QtGui.QColor(224, 234, 246, 0))
            painter.save()
            painter.setPen(QtCore.Qt.PenStyle.NoPen)
            painter.setBrush(g)
            painter.translate(cx, cy)
            painter.scale(1.0, ry / max(1.0, rx))
            painter.drawEllipse(QtCore.QPointF(0, 0), rx, rx)
            painter.restore()
        draw_planes(opacity=0.65)
    elif kind == "sun":
        draw_stars(count=85, opacity=1.0)
        draw_sun_glow(strength=1.0)
        draw_moon(opacity=1.0)
        draw_clouds(density="occasional", storm=False, layer="back")
        draw_planes(opacity=1.0)
        draw_clouds(density="occasional", storm=False, layer="front")
    elif kind == "partly":
        draw_stars(count=60, opacity=0.85)
        draw_sun_glow(strength=0.68)
        draw_moon(opacity=0.88)
        draw_clouds(density="partly", storm=False, layer="back")
        draw_planes(opacity=0.95)
        draw_clouds(density="partly", storm=False, layer="front")
    else:
        draw_stars(count=35, opacity=0.48)
        draw_sun_glow(strength=0.28)
        draw_moon(opacity=0.45)
        draw_clouds(density="full", storm=False, layer="back")
        draw_planes(opacity=0.88)
        draw_clouds(density="full", storm=False, layer="front")

    painter.restore()


def draw_weather_icon(
    painter: QtGui.QPainter,
    rect: QtCore.QRectF,
    kind: str,
    is_night: bool = False,
) -> None:
    """Draw a minimalist Apple-style vector weather icon inside rect (day or night variants)."""
    painter.save()
    painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
    cx, cy = rect.center().x(), rect.center().y()
    s = min(rect.width(), rect.height())

    def draw_sun(sun_cx: float, sun_cy: float, r: float) -> None:
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(QtGui.QColor("#FFD60A"))
        painter.drawEllipse(QtCore.QPointF(sun_cx, sun_cy), r, r)
        pen = QtGui.QPen(QtGui.QColor("#FFD60A"), max(1.5, s * 0.075))
        pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        for deg in range(0, 360, 45):
            rad = math.radians(deg)
            p1 = QtCore.QPointF(sun_cx + math.cos(rad) * (r * 1.35), sun_cy + math.sin(rad) * (r * 1.35))
            p2 = QtCore.QPointF(sun_cx + math.cos(rad) * (r * 1.75), sun_cy + math.sin(rad) * (r * 1.75))
            painter.drawLine(p1, p2)

    def draw_crescent_moon(m_cx: float, m_cy: float, r: float, with_stars: bool = True) -> None:
        outer = QtGui.QPainterPath()
        outer.addEllipse(QtCore.QPointF(m_cx, m_cy), r, r)
        cut = QtGui.QPainterPath()
        cut.addEllipse(QtCore.QPointF(m_cx + r * 0.48, m_cy - r * 0.34), r * 0.86, r * 0.86)
        crescent = outer.subtracted(cut)
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(QtGui.QColor("#E2ECFF"))
        painter.drawPath(crescent)
        if with_stars:
            painter.setBrush(QtGui.QColor(255, 245, 205, 230))
            for dx, dy, sr in ((r * 0.85, -r * 0.72, r * 0.16), (r * 1.15, -r * 0.15, r * 0.11)):
                painter.drawEllipse(QtCore.QPointF(m_cx + dx, m_cy + dy), sr, sr)

    def draw_cloud(c_cx: float, c_cy: float, w: float, alpha: int = 245) -> None:
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(QtGui.QColor(255, 255, 255, alpha))
        h = w * 0.42
        base = QtCore.QRectF(c_cx - w * 0.45, c_cy - h * 0.1, w * 0.9, h * 0.72)
        painter.drawRoundedRect(base, h * 0.36, h * 0.36)
        painter.drawEllipse(QtCore.QPointF(c_cx - w * 0.14, c_cy - h * 0.16), w * 0.22, w * 0.22)
        painter.drawEllipse(QtCore.QPointF(c_cx + w * 0.15, c_cy - h * 0.05), w * 0.17, w * 0.17)

    if kind == "sun":
        if is_night:
            draw_crescent_moon(cx - s * 0.04, cy + s * 0.02, s * 0.28, with_stars=True)
        else:
            draw_sun(cx, cy, s * 0.23)
    elif kind == "partly":
        if is_night:
            draw_crescent_moon(cx - s * 0.16, cy - s * 0.13, s * 0.20, with_stars=False)
        else:
            draw_sun(cx - s * 0.14, cy - s * 0.14, s * 0.17)
        draw_cloud(cx + s * 0.05, cy + s * 0.12, s * 0.72)
    elif kind == "cloud":
        draw_cloud(cx, cy + s * 0.04, s * 0.8)
    elif kind == "fog":
        draw_cloud(cx, cy - s * 0.08, s * 0.74, alpha=215)
        pen = QtGui.QPen(QtGui.QColor(255, 255, 255, 190), max(1.5, s * 0.075))
        pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        for dy in (s * 0.22, s * 0.34):
            painter.drawLine(QtCore.QPointF(cx - s * 0.28, cy + dy), QtCore.QPointF(cx + s * 0.28, cy + dy))
    elif kind == "rain":
        draw_cloud(cx, cy - s * 0.1, s * 0.74)
        pen = QtGui.QPen(QtGui.QColor("#64D2FF"), max(1.6, s * 0.08))
        pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        for dx in (-s * 0.18, 0.0, s * 0.18):
            painter.drawLine(
                QtCore.QPointF(cx + dx, cy + s * 0.18),
                QtCore.QPointF(cx + dx - s * 0.06, cy + s * 0.34),
            )
    elif kind == "snow":
        draw_cloud(cx, cy - s * 0.1, s * 0.74)
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(QtGui.QColor("#E5F4FF"))
        r = max(1.6, s * 0.055)
        for dx, dy in ((-s * 0.18, s * 0.24), (0.0, s * 0.32), (s * 0.18, s * 0.24)):
            painter.drawEllipse(QtCore.QPointF(cx + dx, cy + dy), r, r)
    elif kind == "storm":
        draw_cloud(cx, cy - s * 0.12, s * 0.74, alpha=225)
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(QtGui.QColor("#FFD60A"))
        bolt = QtGui.QPolygonF(
            [
                QtCore.QPointF(cx + s * 0.03, cy + s * 0.08),
                QtCore.QPointF(cx - s * 0.1, cy + s * 0.24),
                QtCore.QPointF(cx + s * 0.01, cy + s * 0.24),
                QtCore.QPointF(cx - s * 0.06, cy + s * 0.41),
                QtCore.QPointF(cx + s * 0.12, cy + s * 0.2),
                QtCore.QPointF(cx + s * 0.01, cy + s * 0.2),
            ]
        )
        painter.drawPolygon(bolt)

    painter.restore()


WEATHER_DEMO_MODES: list[tuple[str, bool, str, str] | None] = [
    ("sun", False, "normal", "Sunny (Demo)"),
    ("sun", True, "normal", "Clear Night (Demo)"),
    ("partly", False, "normal", "Partly Cloudy (Demo)"),
    ("partly", True, "normal", "Partly Cloudy Night (Demo)"),
    ("cloud", False, "normal", "Overcast (Demo)"),
    ("fog", False, "normal", "Fog (Demo)"),
    ("rain", False, "light", "Light Drizzle (Demo)"),
    ("rain", False, "normal", "Rain (Demo)"),
    ("rain", False, "heavy", "Heavy Rain (Demo)"),
    ("storm", False, "heavy", "Thunderstorm (Demo)"),
    ("snow", False, "light", "Light Snow (Demo)"),
    ("snow", False, "heavy", "Heavy Snow (Demo)"),
    None,
]


class PhotoFrameWindow(QtWidgets.QWidget):
    """Fullscreen photo frame with smooth crossfade, Apple-style clock, and weather card."""

    photo_ready = QtCore.Signal(QtGui.QImage, object, str)
    prefetch_ready = QtCore.Signal(QtGui.QImage, object, str)
    weather_ready = QtCore.Signal(object)
    flights_ready = QtCore.Signal(object)
    status_ready = QtCore.Signal(str)

    def __init__(
        self,
        cfg: dict[str, Any],
        target_screen_name: str = "",
        windowed: bool = False,
        config_path: Path = DEFAULT_CONFIG_PATH,
    ) -> None:
        super().__init__()
        self.cfg = cfg
        self._config_path = config_path
        self._target_screen_name = target_screen_name
        self._windowed = windowed
        self._night_mode = False
        self._output_disabled = False
        self._weather_effects = bool(cfg.get("weather_effects", True))
        self._show_flights = bool(cfg.get("show_flights", True))
        self._show_weather_card = bool(cfg.get("show_weather_card", True))
        self._show_captions = bool(cfg.get("show_captions", True))
        self._hover_settings = False
        self._settings_alpha = 0.0
        self._settings_panel: QtWidgets.QFrame | None = None
        self._setting_controls: dict[str, QtWidgets.QPushButton] = {}
        self._location_input: QtWidgets.QLineEdit | None = None
        self._demo_idx = -1
        self._demo_toast_timer = QtCore.QTimer(self)
        self._demo_toast_timer.setSingleShot(True)
        self._demo_toast_timer.timeout.connect(self._clear_demo_toast)
        self.setWindowTitle("Immich Frame")
        self.setMouseTracking(True)
        self.setCursor(QtCore.Qt.CursorShape.BlankCursor)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_OpaquePaintEvent, True)

        self._raw_current: QtGui.QPixmap | None = None
        self._raw_next: QtGui.QPixmap | None = None
        self._focal_current: tuple[float, float] | None = None
        self._focal_next: tuple[float, float] | None = None
        self._caption_current = ""
        self._caption_next = ""
        self._scaled_current: FramedPhoto | None = None
        self._scaled_next: FramedPhoto | None = None
        self._cached_size = QtCore.QSize()
        self._fade_progress = 0.0
        self._photo_shown_at = time_mod.monotonic()
        self._pan_dir = 1
        self._prefetched: tuple[QtGui.QImage, tuple[float, float] | None, str] | None = None

        self._weather: WeatherData | None = None
        self._flights: list[AircraftState] = []
        self._rain_sim = RainSimulation()
        self._sky_cache_key: tuple[Any, ...] | None = None
        self._sky_cache_pix: QtGui.QPixmap | None = None
        self._status_msg = ""
        self._asset_queue: list[str] = []
        self._lock = threading.Lock()
        self._fetching_photo = False
        self._immich: ImmichClient | None = (
            ImmichClient(
                cfg["immich_url"],
                cfg["immich_api_key"],
                favorites_only=bool(cfg.get("favorites_only", False)),
                album_id=str(cfg.get("album_id") or ""),
            )
            if cfg.get("immich_api_key")
            else None
        )

        self.photo_ready.connect(self._on_photo_ready)
        self.prefetch_ready.connect(self._on_prefetch_ready)
        self.weather_ready.connect(self._on_weather_ready)
        self.flights_ready.connect(self._on_flights_ready)
        self.status_ready.connect(self._on_status_ready)

        self._fade_anim = QtCore.QVariantAnimation(self)
        self._fade_anim.setDuration(950)
        self._fade_anim.setStartValue(0.0)
        self._fade_anim.setEndValue(1.0)
        self._fade_anim.setEasingCurve(QtCore.QEasingCurve.Type.OutCubic)
        self._fade_anim.valueChanged.connect(self._on_fade_step)
        self._fade_anim.finished.connect(self._on_fade_finished)

        self._clock_timer = QtCore.QTimer(self)
        self._clock_timer.timeout.connect(self._on_clock_tick)
        self._clock_timer.start(1000)

        self._interval_ms = max(5, int(cfg.get("interval_seconds", 10))) * 1000
        self._photo_timer = QtCore.QTimer(self)
        self._photo_timer.timeout.connect(self.request_next_photo)
        self._photo_timer.start(self._interval_ms)

        self._kb_timer = QtCore.QTimer(self)
        self._kb_timer.timeout.connect(self.update)
        self._kb_timer.start(40)

        self._weather_timer = QtCore.QTimer(self)
        self._weather_timer.timeout.connect(self.request_weather)
        # Retry every 15s until initial weather succeeds, then _on_weather_ready slows to 5 min
        self._weather_timer.start(15 * 1000)

        self._flight_timer = QtCore.QTimer(self)
        self._flight_timer.timeout.connect(self.request_flights)
        self._flight_timer.start(25 * 1000)

        if not self._immich:
            self._status_msg = (
                f"Set immich_api_key in {DEFAULT_CONFIG_PATH} (or IMMICH_API_KEY env var) to load photos"
            )
        elif not self._is_night_now():
            self.request_next_photo()

        if not self._is_night_now():
            self.request_weather()
            self.request_flights()
        QtCore.QTimer.singleShot(200, self._on_clock_tick)

    def _is_night_now(self) -> bool:
        return is_night_hours(
            datetime.now().time(),
            str(self.cfg.get("night_start", "23:00")),
            str(self.cfg.get("night_end", "07:00")),
        )

    def _on_clock_tick(self) -> None:
        night = self._is_night_now()
        if night != self._night_mode:
            self._set_night_mode(night)
        if not self._night_mode:
            self.update()

    def _set_night_mode(self, enabled: bool) -> None:
        self._night_mode = enabled
        if enabled:
            self._photo_timer.stop()
            self._kb_timer.stop()
            if (
                not self._windowed
                and sys.platform.startswith("linux")
                and shutil.which("kscreen-doctor")
                and self.cfg.get("night_power_off", True)
                and self._target_screen_name
                and len(QtWidgets.QApplication.screens()) > 1
            ):
                try:
                    subprocess.run(
                        ["kscreen-doctor", f"output.{self._target_screen_name}.disable"],
                        check=True,
                        timeout=5,
                    )
                    self._output_disabled = True
                    self.hide()
                    return
                except Exception as exc:
                    print(f"kscreen-doctor disable failed: {exc}", file=sys.stderr)
            self.update()
            return

        if self._output_disabled and self._target_screen_name:
            try:
                subprocess.run(
                    ["kscreen-doctor", f"output.{self._target_screen_name}.enable"],
                    check=False,
                    timeout=5,
                )
            except Exception as exc:
                print(f"kscreen-doctor enable failed: {exc}", file=sys.stderr)
            self._output_disabled = False
            QtCore.QTimer.singleShot(1500, self._restore_to_target_screen)
            return

        self._resume_day_mode()

    def attach_to_screen(self, screen: QtGui.QScreen | None) -> None:
        """Bind fullscreen window to the Thunderbolt screen, or hide if disconnected."""
        if self._windowed:
            return
        if screen is None:
            if not self._output_disabled:
                self._target_screen_name = ""
                self._photo_timer.stop()
                self._kb_timer.stop()
                self.hide()
            return

        self._target_screen_name = screen.name()
        if self._night_mode:
            return
        self.create()
        if self.windowHandle() is not None:
            self.windowHandle().setScreen(screen)
        self.setGeometry(screen.geometry())
        self.showFullScreen()
        if not self._photo_timer.isActive():
            self._resume_day_mode()

    def _restore_to_target_screen(self) -> None:
        screens = QtWidgets.QApplication.screens()
        target = next((s for s in screens if s.name() == self._target_screen_name), None)
        if target is None and screens:
            target = screens[1] if len(screens) > 1 else screens[0]
        if target is not None:
            if self.windowHandle() is not None:
                self.windowHandle().setScreen(target)
            self.setGeometry(target.geometry())
        self.showFullScreen()
        self._resume_day_mode()

    def attach_to_screen(self, screen: QtGui.QScreen | None) -> None:
        """Bind fullscreen window to the Thunderbolt screen, or hide if disconnected."""
        if self._windowed:
            return
        if screen is None:
            if not self._output_disabled:
                self._target_screen_name = ""
                self._photo_timer.stop()
                self._kb_timer.stop()
                self.hide()
            return

        self._target_screen_name = screen.name()
        if self._night_mode:
            return
        self.create()
        if self.windowHandle() is not None:
            self.windowHandle().setScreen(screen)
        self.setGeometry(screen.geometry())
        self.showFullScreen()
        if not self._photo_timer.isActive():
            self._resume_day_mode()

    def _resume_day_mode(self) -> None:
        self._photo_timer.start(self._interval_ms)
        self._kb_timer.start(40)
        self.request_next_photo()
        self.request_weather()
        self.update()

    def _settings_btn_rect(self) -> QtCore.QRectF:
        w, h = self.width(), self.height()
        margin_x = max(36, int(w * 0.036))
        margin_y = max(32, int(h * 0.042))
        scale = max(0.75, min(1.35, h / 1080.0))
        s = 38.0 * scale
        return QtCore.QRectF(w - margin_x - s, margin_y, s, s)

    def _in_settings_hover_zone(self, pos: QtCore.QPointF) -> bool:
        rect = self._settings_btn_rect()
        return rect.adjusted(-54, -22, 26, 36).contains(pos)

    def _persist_cfg(self, **updates: Any) -> None:
        self.cfg.update(updates)
        try:
            save_config(self._config_path, updates)
        except Exception as exc:
            print(f"Config save failed: {exc}", file=sys.stderr)

    def _toggle_option(self, key: str) -> None:
        val = not bool(self.cfg.get(key, True))
        self._persist_cfg(**{key: val})
        if key == "weather_effects":
            self._weather_effects = val
        elif key == "show_flights":
            self._show_flights = val
            if val:
                self.request_flights()
        elif key == "show_weather_card":
            self._show_weather_card = val
        elif key == "show_captions":
            self._show_captions = val
        elif key == "favorites_only" and self._immich is not None:
            self._immich.favorites_only = val
            with self._lock:
                self._asset_queue.clear()
            self._prefetched = None
            self.request_next_photo()
        self._sync_settings_ui()
        self.update()

    def _cycle_interval(self) -> None:
        steps = (5, 10, 15, 30, 60, 300)
        cur = int(self.cfg.get("interval_seconds", 10))
        nxt = steps[(steps.index(cur) + 1) % len(steps)] if cur in steps else 10
        self._interval_ms = nxt * 1000
        self._photo_timer.start(self._interval_ms)
        self._persist_cfg(interval_seconds=nxt)
        self._sync_settings_ui()

    def _toggle_temp_unit(self) -> None:
        nxt = "F" if str(self.cfg.get("temp_unit", "C")).upper() == "C" else "C"
        self._persist_cfg(temp_unit=nxt)
        self.request_weather()
        self._sync_settings_ui()

    def _apply_location(self) -> None:
        if self._location_input is None:
            return
        city, lat, lon = parse_location_input(self._location_input.text())
        self._persist_cfg(city=city, lat=lat, lon=lon)
        self._location_input.clearFocus()
        self._weather = None
        self._flights = []
        self._sky_cache_key = None
        label = f"{lat:.2f}, {lon:.2f}" if (lat is not None and lon is not None) else (city or "Auto")
        self._status_msg = f"Location: {label}"
        self._demo_toast_timer.start(2500)
        self.request_weather()
        self._sync_settings_ui()
        self.update()

    def _sync_settings_ui(self) -> None:
        if not self._setting_controls:
            return
        for key in ("weather_effects", "show_flights", "show_weather_card", "show_captions", "favorites_only"):
            btn = self._setting_controls.get(key)
            if btn is not None:
                on = bool(self.cfg.get(key, key != "favorites_only"))
                btn.setText("On" if on else "Off")
                btn.setProperty("active", on)
                btn.style().unpolish(btn)
                btn.style().polish(btn)
        if "interval" in self._setting_controls:
            sec = int(self.cfg.get("interval_seconds", 10))
            self._setting_controls["interval"].setText(f"{sec // 60}m" if sec >= 60 else f"{sec}s")
        if "temp_unit" in self._setting_controls:
            self._setting_controls["temp_unit"].setText(f"°{str(self.cfg.get('temp_unit', 'C')).upper()}")
        if "demo" in self._setting_controls:
            mode = WEATHER_DEMO_MODES[self._demo_idx] if self._demo_idx >= 0 else None
            self._setting_controls["demo"].setText(mode[3].replace(" (Demo)", "") if mode else "Live")
        if self._location_input is not None and not self._location_input.hasFocus():
            lat, lon = self.cfg.get("lat"), self.cfg.get("lon")
            city = str(self.cfg.get("city") or "").strip()
            if lat is not None and lon is not None:
                self._location_input.setText(f"{float(lat):.2f}, {float(lon):.2f}")
            elif city:
                self._location_input.setText(city)
            else:
                self._location_input.setText("")
            resolved = self._weather.city if (self._weather and self._weather.city) else ""
            self._location_input.setPlaceholderText(f"Auto ({resolved})" if resolved else "City / Auto")

    def _ensure_settings_panel(self) -> QtWidgets.QFrame:
        if self._settings_panel is not None:
            return self._settings_panel
        panel = QtWidgets.QFrame(self)
        panel.setObjectName("QuickSettings")
        panel.setCursor(QtCore.Qt.CursorShape.ArrowCursor)
        panel.setStyleSheet(
            """
            #QuickSettings {
                background: rgba(16, 20, 30, 228);
                border: 1px solid rgba(255, 255, 255, 42);
                border-radius: 16px;
            }
            QLabel { color: rgba(255, 255, 255, 225); font-size: 13px; background: transparent; }
            QLabel#Heading { color: rgba(255, 255, 255, 145); font-size: 11px; font-weight: 600; letter-spacing: 1px; }
            QLineEdit {
                background: rgba(255, 255, 255, 18);
                color: #ffffff;
                border: 1px solid rgba(255, 255, 255, 34);
                border-radius: 8px;
                padding: 4px 8px;
                font-size: 12px;
            }
            QLineEdit:focus { border-color: rgba(125, 192, 255, 210); background: rgba(255, 255, 255, 26); }
            QPushButton {
                background: rgba(255, 255, 255, 24);
                color: rgba(255, 255, 255, 210);
                border: 1px solid rgba(255, 255, 255, 28);
                border-radius: 10px;
                padding: 4px 10px;
                font-size: 12px;
                min-width: 44px;
            }
            QPushButton:hover { background: rgba(255, 255, 255, 42); }
            QPushButton[active="true"] {
                background: rgba(56, 152, 255, 195);
                border-color: rgba(125, 192, 255, 220);
                color: #ffffff;
                font-weight: 600;
            }
            """
        )
        layout = QtWidgets.QVBoxLayout(panel)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(8)
        hdr = QtWidgets.QLabel("QUICK SETTINGS")
        hdr.setObjectName("Heading")
        layout.addWidget(hdr)

        def add_row(label: str, key: str, callback: Any) -> None:
            row = QtWidgets.QHBoxLayout()
            row.setSpacing(10)
            row.addWidget(QtWidgets.QLabel(label), 1)
            btn = QtWidgets.QPushButton()
            btn.clicked.connect(callback)
            self._setting_controls[key] = btn
            row.addWidget(btn)
            layout.addLayout(row)

        for label, key in (
            ("Weather & Sky", "weather_effects"),
            ("Overhead Flights", "show_flights"),
            ("Forecast Card", "show_weather_card"),
            ("Photo Captions", "show_captions"),
            ("Favorites Only", "favorites_only"),
        ):
            add_row(label, key, lambda _checked=False, k=key: self._toggle_option(k))

        add_row("Slide Interval", "interval", self._cycle_interval)
        add_row("Temp Unit", "temp_unit", self._toggle_temp_unit)
        add_row("Sky Preview", "demo", lambda _checked=False: (self.cycle_weather_demo(), self._sync_settings_ui()))

        loc_row = QtWidgets.QHBoxLayout()
        loc_row.setSpacing(6)
        loc_row.addWidget(QtWidgets.QLabel("Location"))
        loc_input = QtWidgets.QLineEdit()
        loc_input.returnPressed.connect(self._apply_location)
        self._location_input = loc_input
        loc_row.addWidget(loc_input, 1)
        loc_btn = QtWidgets.QPushButton("Set")
        loc_btn.clicked.connect(self._apply_location)
        loc_row.addWidget(loc_btn)
        layout.addLayout(loc_row)

        actions = QtWidgets.QHBoxLayout()
        actions.setSpacing(6)
        for text, cb in (
            ("Next", self.request_next_photo),
            ("Screen", lambda _checked=False: self.showNormal() if self.isFullScreen() else self.showFullScreen()),
            ("Quit", QtWidgets.QApplication.quit),
        ):
            b = QtWidgets.QPushButton(text)
            b.clicked.connect(cb)
            actions.addWidget(b)
        layout.addSpacing(4)
        layout.addLayout(actions)
        panel.setFixedWidth(284)
        panel.adjustSize()
        panel.hide()
        self._settings_panel = panel
        self._sync_settings_ui()
        return panel

    def _position_settings_panel(self) -> None:
        if self._settings_panel is None or self._settings_panel.isHidden():
            return
        btn = self._settings_btn_rect()
        pw = self._settings_panel.width()
        x = max(12, int(btn.right() - pw))
        y = int(btn.bottom() + 10)
        self._settings_panel.move(x, y)

    def _toggle_settings_panel(self, force_close: bool = False) -> None:
        panel = self._ensure_settings_panel()
        if force_close or not panel.isHidden():
            panel.hide()
            self.setCursor(QtCore.Qt.CursorShape.ArrowCursor if self._hover_settings else QtCore.Qt.CursorShape.BlankCursor)
        else:
            self._sync_settings_ui()
            panel.adjustSize()
            panel.show()
            panel.raise_()
            self._position_settings_panel()
            self.setCursor(QtCore.Qt.CursorShape.ArrowCursor)
        self.update()

    def mouseMoveEvent(self, event: QtGui.QMouseEvent) -> None:
        hovered = self._in_settings_hover_zone(event.position())
        panel_open = self._settings_panel is not None and not self._settings_panel.isHidden()
        if hovered != self._hover_settings:
            self._hover_settings = hovered
            self.update()
        self.setCursor(QtCore.Qt.CursorShape.ArrowCursor if (hovered or panel_open) else QtCore.Qt.CursorShape.BlankCursor)
        super().mouseMoveEvent(event)

    def leaveEvent(self, event: QtCore.QEvent) -> None:
        if self._hover_settings:
            self._hover_settings = False
            self.update()
        panel_open = self._settings_panel is not None and not self._settings_panel.isHidden()
        if not panel_open:
            self.setCursor(QtCore.Qt.CursorShape.BlankCursor)
        super().leaveEvent(event)

    def mousePressEvent(self, event: QtGui.QMouseEvent) -> None:
        if event.button() == QtCore.Qt.MouseButton.LeftButton:
            if self._settings_btn_rect().adjusted(-8, -8, 8, 8).contains(event.position()):
                self._toggle_settings_panel()
                return
            if self._settings_panel is not None and not self._settings_panel.isHidden():
                self._toggle_settings_panel(force_close=True)
                return
        super().mousePressEvent(event)

    def keyPressEvent(self, event: QtGui.QKeyEvent) -> None:
        key = event.key()
        if key == QtCore.Qt.Key.Key_Escape and self._settings_panel is not None and not self._settings_panel.isHidden():
            self._toggle_settings_panel(force_close=True)
            return
        if key in (QtCore.Qt.Key.Key_Escape, QtCore.Qt.Key.Key_Q):
            QtWidgets.QApplication.quit()
        elif key in (QtCore.Qt.Key.Key_Right, QtCore.Qt.Key.Key_Space):
            self.request_next_photo()
        elif key == QtCore.Qt.Key.Key_W:
            self._toggle_option("weather_effects")
        elif key == QtCore.Qt.Key.Key_Period:
            self.cycle_weather_demo()
            self._sync_settings_ui()
        elif key == QtCore.Qt.Key.Key_F:
            if self.isFullScreen():
                self.showNormal()
            else:
                self.showFullScreen()

    def resizeEvent(self, event: QtGui.QResizeEvent) -> None:
        super().resizeEvent(event)
        self._rebuild_scaled_cache()
        self._position_settings_panel()

    def _rebuild_scaled_cache(self) -> None:
        size = self.size()
        if size == self._cached_size:
            return
        self._cached_size = size
        if self._raw_current is not None:
            self._scaled_current = compose_frame_pixmap(self._raw_current, size, self._focal_current)
        if self._raw_next is not None:
            self._scaled_next = compose_frame_pixmap(self._raw_next, size, self._focal_next)

    def _fetch_one_in_background(self, target_signal: QtCore.SignalInstance) -> None:
        if not self._immich or self._fetching_photo:
            return
        self._fetching_photo = True

        def worker() -> None:
            assert self._immich is not None
            try:
                with self._lock:
                    if not self._asset_queue:
                        self._asset_queue = self._immich.fetch_random_ids(50)
                    asset_id = self._asset_queue.pop(0) if self._asset_queue else None

                if not asset_id:
                    self.status_ready.emit("No photos found in Immich")
                    return

                raw = self._immich.fetch_photo_bytes(asset_id)
                img = QtGui.QImage.fromData(raw)
                if img.isNull():
                    self.status_ready.emit("Failed to decode photo")
                    return
                focal, caption = self._immich.fetch_asset_context(asset_id)
                self.status_ready.emit("")
                target_signal.emit(img, focal, caption)
            except Exception as exc:
                self.status_ready.emit(f"Immich: {exc}")
            finally:
                self._fetching_photo = False

        threading.Thread(target=worker, daemon=True).start()

    def request_next_photo(self) -> None:
        if not self._immich:
            return
        if self._prefetched is not None:
            img, focal, caption = self._prefetched
            self._prefetched = None
            self._on_photo_ready(img, focal, caption)
            return
        self._fetch_one_in_background(self.photo_ready)

    def request_weather(self) -> None:
        def worker() -> None:
            try:
                with requests.Session() as session:
                    data = fetch_weather(self.cfg, session)
                self.weather_ready.emit(data)
            except Exception as exc:
                print(f"Weather fetch failed: {exc}", file=sys.stderr)

        threading.Thread(target=worker, daemon=True).start()

    def request_flights(self) -> None:
        loc: tuple[float, float] | None = None
        if self._weather is not None and self._weather.lat is not None and self._weather.lon is not None:
            loc = (self._weather.lat, self._weather.lon)
        elif self.cfg.get("lat") is not None and self.cfg.get("lon") is not None:
            loc = (float(self.cfg["lat"]), float(self.cfg["lon"]))

        def worker() -> None:
            try:
                with requests.Session() as session:
                    crafts = fetch_overhead_flights(self.cfg, session, loc=loc)
                self.flights_ready.emit(crafts)
            except Exception as exc:
                print(f"Flight fetch failed: {exc}", file=sys.stderr)

        threading.Thread(target=worker, daemon=True).start()

    @QtCore.Slot(object)
    def _on_flights_ready(self, crafts: list[AircraftState]) -> None:
        self._flights = crafts
        self.update()

    @QtCore.Slot(QtGui.QImage, object, str)
    def _on_prefetch_ready(self, img: QtGui.QImage, focal: object, caption: str) -> None:
        focal_pt = focal if isinstance(focal, tuple) else None
        self._prefetched = (img, focal_pt, caption)

    @QtCore.Slot(QtGui.QImage, object, str)
    def _on_photo_ready(self, img: QtGui.QImage, focal: object, caption: str) -> None:
        pix = QtGui.QPixmap.fromImage(img)
        focal_pt = focal if isinstance(focal, tuple) else None
        if self._raw_current is None:
            self._raw_current = pix
            self._focal_current = focal_pt
            self._caption_current = caption
            self._scaled_current = compose_frame_pixmap(pix, self.size(), focal_pt)
            self._photo_shown_at = time_mod.monotonic()
            self.update()
            self._fetch_one_in_background(self.prefetch_ready)
            return

        self._raw_next = pix
        self._focal_next = focal_pt
        self._caption_next = caption
        self._scaled_next = compose_frame_pixmap(pix, self.size(), focal_pt)
        self._fade_progress = 0.0
        self._fade_anim.stop()
        self._fade_anim.start()
        self._fetch_one_in_background(self.prefetch_ready)

    @QtCore.Slot(object)
    def _on_fade_step(self, value: float) -> None:
        self._fade_progress = float(value)
        self.update()

    @QtCore.Slot()
    def _on_fade_finished(self) -> None:
        if self._raw_next is not None:
            self._raw_current = self._raw_next
            self._focal_current = self._focal_next
            self._caption_current = self._caption_next
            self._scaled_current = self._scaled_next
            self._raw_next = None
            self._focal_next = None
            self._caption_next = ""
            self._scaled_next = None
            self._photo_shown_at = time_mod.monotonic()
            self._pan_dir *= -1
        self._fade_progress = 0.0
        self.update()

    @QtCore.Slot(object)
    def _on_weather_ready(self, data: WeatherData) -> None:
        self._weather = data
        self._sky_cache_key = None
        self._weather_timer.start(5 * 60 * 1000)
        if self._show_flights:
            self.request_flights()
        self._sync_settings_ui()
        self.update()

    def cycle_weather_demo(self) -> None:
        """Cycle through weather animation demo modes and return to live weather."""
        self._demo_idx = (self._demo_idx + 1) % len(WEATHER_DEMO_MODES)
        mode = WEATHER_DEMO_MODES[self._demo_idx]
        if mode is None:
            self._demo_idx = -1
            self._status_msg = "Weather: Live"
        else:
            self._status_msg = f"Weather: {mode[3]}"
        self._demo_toast_timer.start(2500)
        self.update()

    def _clear_demo_toast(self) -> None:
        if self._status_msg.startswith(("Weather: ", "Location: ")):
            self._status_msg = ""
            self.update()

    @QtCore.Slot(str)
    def _on_status_ready(self, msg: str) -> None:
        self._status_msg = msg
        self.update()

    def _get_sky_backdrop(self, w: int, h: int, sky: SkyState, eff_kind: str) -> QtGui.QPixmap:
        sun_key = (round(sky.sun_pos[0], 2), round(sky.sun_pos[1], 2)) if sky.sun_pos else None
        key = (w, h, sky.top_rgb, sky.mid_rgb, sky.horizon_rgb, sun_key, eff_kind)
        if self._sky_cache_key != key or self._sky_cache_pix is None:
            self._sky_cache_pix = build_sky_backdrop(w, h, sky)
            self._sky_cache_key = key
        return self._sky_cache_pix

    def paintEvent(self, _event: QtGui.QPaintEvent) -> None:
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QtGui.QPainter.RenderHint.TextAntialiasing, True)

        w, h = self.width(), self.height()
        if self._night_mode:
            painter.fillRect(0, 0, w, h, QtGui.QColor("#000000"))
            painter.end()
            return
        self._rebuild_scaled_cache()

        # 1. Background / photo with Ken Burns pan+zoom, continuous behind-photo weather, and RTL turbulent wave
        now = datetime.now()
        demo = WEATHER_DEMO_MODES[self._demo_idx] if self._demo_idx >= 0 else None
        is_night = demo[1] if demo is not None else is_weather_night(now, self._weather)
        eff_kind = demo[0] if demo is not None else (self._weather.icon if self._weather is not None else "sun")
        eff_intensity = demo[2] if demo is not None else (infer_weather_intensity(self._weather.condition) if self._weather is not None else "normal")
        sample_now = now
        if demo is not None:
            if demo[1] and not is_weather_night(now, self._weather):
                sample_now = datetime(now.year, now.month, now.day, 0, 20)
            elif not demo[1] and is_weather_night(now, self._weather):
                sample_now = datetime(now.year, now.month, now.day, 8, 15)
        sky = compute_sky_state(sample_now, self._weather, weather_kind=eff_kind, is_storm=(eff_kind == "storm"))
        sky_pix = self._get_sky_backdrop(w, h, sky, eff_kind)

        now_t = time_mod.monotonic()
        painter.fillRect(0, 0, w, h, QtGui.QColor("#050914"))
        p = self._fade_progress if (self._scaled_next is not None and self._fade_progress > 0.0) else 0.0

        def draw_backdrop(framed: FramedPhoto, apply_kb: bool) -> None:
            painter.save()
            painter.setRenderHint(QtGui.QPainter.RenderHint.SmoothPixmapTransform, True)
            if framed.fg is not None:
                painter.drawPixmap(0, 0, sky_pix)
                painter.restore()
                return
            if apply_kb:
                elapsed = max(0.0, now_t - self._photo_shown_at)
                t = min(1.0, elapsed / max(1.0, self._interval_ms / 1000.0))
                zoom = 1.015 + 0.03 * t
                pan_x = self._pan_dir * (t - 0.5) * w * 0.025
                painter.translate(w / 2.0 + pan_x, h / 2.0)
                painter.scale(zoom, zoom)
                painter.translate(-w / 2.0, -h / 2.0)
            painter.drawPixmap(0, 0, framed.backdrop)
            painter.restore()

        def draw_live_weather() -> None:
            loc: tuple[float, float] | None = None
            if self._weather is not None and self._weather.lat is not None and self._weather.lon is not None:
                loc = (self._weather.lat, self._weather.lon)
            elif self.cfg.get("lat") is not None and self.cfg.get("lon") is not None:
                loc = (float(self.cfg["lat"]), float(self.cfg["lon"]))
            utc_now = datetime.now(timezone.utc)
            vis_flights = self._flights if self._show_flights else None
            if demo is not None or (self._weather_effects and self._weather is not None):
                draw_weather_effects(
                    painter,
                    w,
                    h,
                    eff_kind,
                    is_night,
                    now_t,
                    eff_intensity,
                    backdrop=sky_pix,
                    location=loc,
                    now_utc=utc_now,
                    flights=vis_flights,
                    rain_sim=self._rain_sim,
                    sky_state=sky,
                )

        if p == 0.0 or self._scaled_next is None:
            if self._scaled_current is not None:
                draw_backdrop(self._scaled_current, apply_kb=True)
                if self._scaled_current.fg is not None:
                    draw_live_weather()
                    if self._scaled_current.fg_pos is not None:
                        painter.drawPixmap(self._scaled_current.fg_pos, self._scaled_current.fg)
        else:
            # Right-to-left turbulent liquid wave reveal
            wave_amp = w * 0.045 * math.sin(math.pi * min(1.0, max(0.0, p))) + w * 0.015
            base_x = (w + wave_amp * 1.5) - p * (w + wave_amp * 3.0)
            steps = 48
            front_pts: list[QtCore.QPointF] = []
            for i in range(steps + 1):
                yf = i / steps
                turb = (
                    0.55 * math.sin(yf * 5.2 + p * 6.5)
                    + 0.30 * math.sin(yf * 11.7 - p * 9.0 + 1.3)
                    + 0.15 * math.sin(yf * 21.0 + p * 13.0 + 2.7)
                )
                front_pts.append(QtCore.QPointF(base_x + turb * wave_amp, yf * h))

            pool_path = QtGui.QPainterPath()
            pool_path.moveTo(w + 40.0, 0.0)
            for pt in front_pts:
                pool_path.lineTo(pt)
            pool_path.lineTo(w + 40.0, float(h))
            pool_path.closeSubpath()

            crest_w = w * 0.045
            ribbon_path = QtGui.QPainterPath()
            ribbon_path.moveTo(front_pts[0])
            for pt in front_pts[1:]:
                ribbon_path.lineTo(pt)
            for pt in reversed(front_pts):
                ribbon_path.lineTo(pt.x() + crest_w, pt.y())
            ribbon_path.closeSubpath()

            # A. Backdrops split by turbulent wavefront (no offscreen buffer needed)
            if self._scaled_current is not None:
                draw_backdrop(self._scaled_current, apply_kb=False)
            painter.save()
            painter.setClipPath(pool_path)
            draw_backdrop(self._scaled_next, apply_kb=False)
            painter.setClipPath(ribbon_path)
            painter.translate(w / 2.0 - 6.0, h / 2.0)
            painter.scale(1.015, 1.015)
            painter.translate(-w / 2.0, -h / 2.0)
            draw_backdrop(self._scaled_next, apply_kb=False)
            painter.restore()

            # B. Continuous live weather drawn once at live now_t (never freezes or snaps!)
            has_portrait = (
                (self._scaled_current is not None and self._scaled_current.fg is not None)
                or self._scaled_next.fg is not None
            )
            if has_portrait:
                draw_live_weather()

            # C. Foreground portrait photos clipped cleanly to their side of the wave
            if self._scaled_current is not None and self._scaled_current.fg is not None and self._scaled_current.fg_pos is not None:
                full_rect = QtGui.QPainterPath()
                full_rect.addRect(0.0, 0.0, float(w), float(h))
                left_path = full_rect.subtracted(pool_path)
                painter.save()
                painter.setClipPath(left_path)
                painter.drawPixmap(self._scaled_current.fg_pos, self._scaled_current.fg)
                painter.restore()

            if self._scaled_next.fg is not None and self._scaled_next.fg_pos is not None:
                painter.save()
                painter.setClipPath(pool_path)
                painter.drawPixmap(self._scaled_next.fg_pos, self._scaled_next.fg)
                painter.setClipPath(ribbon_path)
                painter.translate(w / 2.0 - 6.0, h / 2.0)
                painter.scale(1.015, 1.015)
                painter.translate(-w / 2.0, -h / 2.0)
                painter.drawPixmap(self._scaled_next.fg_pos, self._scaled_next.fg)
                painter.restore()

            # D. Soft liquid wave specular highlight & trough shadow along the wavefront
            fade_out = math.sin(math.pi * min(1.0, max(0.0, p)))
            wave_line = QtGui.QPainterPath(front_pts[0])
            for pt in front_pts[1:]:
                wave_line.lineTo(pt)

            painter.save()
            painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
            for dx, width, col in (
                (14.0, 26.0, QtGui.QColor(10, 22, 38, int(44 * fade_out))),
                (4.0, 14.0, QtGui.QColor(220, 240, 255, int(68 * fade_out))),
                (1.0, 4.5, QtGui.QColor(255, 255, 255, int(55 * fade_out))),
            ):
                painter.save()
                painter.translate(dx, 0.0)
                pen = QtGui.QPen(col, width)
                pen.setJoinStyle(QtCore.Qt.PenJoinStyle.RoundJoin)
                pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
                painter.setPen(pen)
                painter.drawPath(wave_line)
                painter.restore()
            painter.restore()

        # 2. Subtle bottom scrim for crisp Apple-like legibility
        scrim_h = int(h * 0.34)
        grad = QtGui.QLinearGradient(0, h - scrim_h, 0, h)
        grad.setColorAt(0.0, QtGui.QColor(0, 0, 0, 0))
        grad.setColorAt(0.55, QtGui.QColor(0, 0, 0, 95))
        grad.setColorAt(1.0, QtGui.QColor(0, 0, 0, 175))
        painter.fillRect(0, h - scrim_h, w, scrim_h, grad)

        margin_x = max(36, int(w * 0.036))
        margin_y = max(32, int(h * 0.042))
        scale = max(0.75, min(1.35, h / 1080.0))

        # 3. Bottom-left: Photo caption + Date + Time (portable 12h formatting across Win/Mac/Linux)
        time_str = f"{now.hour % 12 or 12}:{now.minute:02d}"
        ampm_str = "AM" if now.hour < 12 else "PM"
        date_str = f"{now:%A, %B} {now.day}".upper()

        def ui_font(pt: int, weight: QtGui.QFont.Weight = QtGui.QFont.Weight.Normal, spacing: float = 0.0) -> QtGui.QFont:
            font = QtGui.QFont()
            font.setFamilies(["SF Pro Display", "Segoe UI", "Noto Sans", "Inter", "Helvetica Neue"])
            font.setPointSize(pt)
            font.setWeight(weight)
            if spacing:
                font.setLetterSpacing(QtGui.QFont.SpacingType.AbsoluteSpacing, spacing)
            return font

        time_font = ui_font(int(86 * scale), QtGui.QFont.Weight.Light, -2.5 * scale)
        painter.setFont(time_font)
        time_fm = QtGui.QFontMetrics(time_font)
        time_h = time_fm.ascent()

        date_font = ui_font(int(18 * scale), QtGui.QFont.Weight.DemiBold, 2.4 * scale)
        date_fm = QtGui.QFontMetrics(date_font)

        # Align clock baseline with the bottom text row inside the weather card.
        time_baseline_y = h - margin_y - int(22 * scale)
        date_baseline_y = time_baseline_y - time_h - int(10 * scale)

        if self._caption_current and self._show_captions:
            cap_font = ui_font(int(12 * scale), QtGui.QFont.Weight.Medium, 1.8 * scale)
            cap_baseline_y = date_baseline_y - date_fm.ascent() - int(10 * scale)
            painter.setFont(cap_font)
            painter.setPen(QtGui.QColor(0, 0, 0, 110))
            painter.drawText(margin_x + 1, cap_baseline_y + 1, self._caption_current)
            painter.setPen(QtGui.QColor(255, 255, 255, 175))
            painter.drawText(margin_x, cap_baseline_y, self._caption_current)

        ampm_font = ui_font(int(24 * scale), QtGui.QFont.Weight.DemiBold, 1.5 * scale)
        ampm_x = margin_x + time_fm.horizontalAdvance(time_str) + int(12 * scale)

        # Subtle text shadow
        painter.setPen(QtGui.QColor(0, 0, 0, 110))
        painter.setFont(date_font)
        painter.drawText(margin_x + 1, date_baseline_y + 1, date_str)
        painter.setFont(time_font)
        painter.drawText(margin_x + 2, time_baseline_y + 2, time_str)
        painter.setFont(ampm_font)
        painter.drawText(ampm_x + 1, time_baseline_y + 1, ampm_str)

        painter.setPen(QtGui.QColor(255, 255, 255, 215))
        painter.setFont(date_font)
        painter.drawText(margin_x, date_baseline_y, date_str)
        painter.setPen(QtGui.QColor(255, 255, 255, 250))
        painter.setFont(time_font)
        painter.drawText(margin_x, time_baseline_y, time_str)
        painter.setPen(QtGui.QColor(255, 255, 255, 200))
        painter.setFont(ampm_font)
        painter.drawText(ampm_x, time_baseline_y, ampm_str)

        # 4. Bottom-right: Frosted glass weather + 5-day forecast card
        if self._weather is not None and self._show_weather_card:
            self._draw_weather_card(painter, w, h, margin_x, margin_y, scale, self._weather, is_night=is_night)

        # 4b. Top-left: Subtle small overhead aircraft callsigns
        if self._flights and self._weather_effects and self._show_flights:
            fl_font = ui_font(max(7, int(8 * scale)), QtGui.QFont.Weight.Medium, 0.5 * scale)
            painter.setFont(fl_font)
            fl_fm = QtGui.QFontMetrics(fl_font)
            line_step = fl_fm.height() + int(2 * scale)
            for idx, ac in enumerate(self._flights[:5]):
                label = f"✈ {ac.callsign}"
                if ac.ac_type:
                    label += f" · {ac.ac_type}"
                label += f" · {max(1, round(ac.alt_ft / 1000))}k ft"
                ly = margin_y + fl_fm.ascent() + idx * line_step
                painter.setPen(QtGui.QColor(0, 0, 0, 115))
                painter.drawText(margin_x + 1, ly + 1, label)
                painter.setPen(QtGui.QColor(255, 255, 255, 140))
                painter.drawText(margin_x, ly, label)

        # 4c. Top-right: Hidden hover-reveal settings gear button
        panel_open = self._settings_panel is not None and not self._settings_panel.isHidden()
        target_alpha = 1.0 if (self._hover_settings or panel_open) else 0.0
        self._settings_alpha += (target_alpha - self._settings_alpha) * 0.28
        if self._settings_alpha > 0.02:
            btn_r = self._settings_btn_rect()
            painter.save()
            painter.setOpacity(self._settings_alpha)
            painter.setPen(QtGui.QPen(QtGui.QColor(255, 255, 255, 55), 1.0))
            painter.setBrush(QtGui.QColor(18, 22, 32, 185))
            painter.drawEllipse(btn_r)
            cx_g, cy_g = btn_r.center().x(), btn_r.center().y()
            gr = btn_r.width() * 0.24
            pen_g = QtGui.QPen(QtGui.QColor(255, 255, 255, 230), max(1.6, btn_r.width() * 0.055))
            pen_g.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
            painter.setPen(pen_g)
            for deg in range(0, 360, 45):
                ang = math.radians(deg)
                painter.drawLine(
                    QtCore.QPointF(cx_g + math.cos(ang) * gr * 0.85, cy_g + math.sin(ang) * gr * 0.85),
                    QtCore.QPointF(cx_g + math.cos(ang) * gr * 1.25, cy_g + math.sin(ang) * gr * 1.25),
                )
            painter.setBrush(QtGui.QColor(18, 22, 32, 220))
            painter.drawEllipse(QtCore.QPointF(cx_g, cy_g), gr * 0.72, gr * 0.72)
            painter.restore()

        # 5. Optional status banner (e.g., missing API key)
        if self._status_msg:
            status_font = QtGui.QFont("Noto Sans", int(13 * scale))
            painter.setFont(status_font)
            fm = QtGui.QFontMetrics(status_font)
            tw = fm.horizontalAdvance(self._status_msg) + 32
            th = fm.height() + 18
            pill = QtCore.QRectF((w - tw) / 2, margin_y, tw, th)
            painter.setPen(QtGui.QPen(QtGui.QColor(255, 255, 255, 45), 1))
            painter.setBrush(QtGui.QColor(18, 18, 22, 180))
            painter.drawRoundedRect(pill, th / 2, th / 2)
            painter.setPen(QtGui.QColor(255, 255, 255, 230))
            painter.drawText(pill, QtCore.Qt.AlignmentFlag.AlignCenter, self._status_msg)

        painter.end()

    def _draw_weather_card(
        self,
        painter: QtGui.QPainter,
        w: int,
        h: int,
        margin_x: int,
        margin_y: int,
        scale: float,
        weather: WeatherData,
        is_night: bool = False,
    ) -> None:
        has_summary = bool(weather.summary)
        card_w = int(490 * scale)
        card_h = int((250 if has_summary else 228) * scale)
        pad = int(26 * scale)
        card_rect = QtCore.QRectF(w - margin_x - card_w, h - margin_y - card_h, card_w, card_h)

        # Translucent dark glass card
        painter.setPen(QtGui.QPen(QtGui.QColor(255, 255, 255, 45), 1.2))
        painter.setBrush(QtGui.QColor(16, 18, 24, 155))
        painter.drawRoundedRect(card_rect, 26 * scale, 26 * scale)

        # Top row: current weather icon (day/night aware) + temp + condition/city
        icon_size = 58 * scale
        icon_rect = QtCore.QRectF(card_rect.left() + pad, card_rect.top() + pad - 2 * scale, icon_size, icon_size)
        draw_weather_icon(painter, icon_rect, weather.icon, is_night=is_night)

        temp_font = QtGui.QFont("Noto Sans", int(44 * scale))
        temp_font.setWeight(QtGui.QFont.Weight.Light)
        painter.setFont(temp_font)
        painter.setPen(QtGui.QColor(255, 255, 255, 250))
        temp_str = f"{weather.temp}°"
        temp_rect = QtCore.QRectF(
            icon_rect.right() + 14 * scale,
            card_rect.top() + pad - 6 * scale,
            130 * scale,
            64 * scale,
        )
        painter.drawText(temp_rect, QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter, temp_str)

        meta_x = temp_rect.left() + QtGui.QFontMetrics(temp_font).horizontalAdvance(temp_str) + 16 * scale
        meta_w = card_rect.right() - pad - meta_x
        city_font = QtGui.QFont("Noto Sans", int(16 * scale))
        city_font.setWeight(QtGui.QFont.Weight.DemiBold)
        cond_font = QtGui.QFont("Noto Sans", int(14 * scale))

        painter.setFont(city_font)
        painter.setPen(QtGui.QColor(255, 255, 255, 240))
        painter.drawText(
            QtCore.QRectF(meta_x, card_rect.top() + pad, meta_w, 26 * scale),
            QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignVCenter,
            weather.city,
        )
        painter.setFont(cond_font)
        painter.setPen(QtGui.QColor(255, 255, 255, 185))
        cond_label = (
            "Clear Night" if (is_night and weather.condition in ("Clear", "Mainly Clear")) else weather.condition
        )
        painter.drawText(
            QtCore.QRectF(meta_x, card_rect.top() + pad + 26 * scale, meta_w, 24 * scale),
            QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignVCenter,
            cond_label,
        )

        div_offset = 68
        if has_summary:
            sum_font = QtGui.QFont("Noto Sans", int(11.5 * scale))
            painter.setFont(sum_font)
            sum_fm = QtGui.QFontMetrics(sum_font)
            sum_text = sum_fm.elidedText(weather.summary, QtCore.Qt.TextElideMode.ElideRight, int(card_w - 2 * pad))
            painter.setPen(QtGui.QColor(255, 255, 255, 175))
            painter.drawText(
                QtCore.QRectF(card_rect.left() + pad, card_rect.top() + pad + 62 * scale, card_w - 2 * pad, 20 * scale),
                QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter,
                sum_text,
            )
            div_offset = 90

        # Hairline divider
        div_y = card_rect.top() + pad + div_offset * scale
        painter.setPen(QtGui.QPen(QtGui.QColor(255, 255, 255, 34), 1.0))
        painter.drawLine(QtCore.QPointF(card_rect.left() + pad, div_y), QtCore.QPointF(card_rect.right() - pad, div_y))

        # Bottom row: 5-day forecast
        days = weather.forecast[:5]
        if not days:
            return
        col_w = (card_w - 2 * pad) / len(days)
        day_font = QtGui.QFont("Noto Sans", int(13 * scale))
        day_font.setWeight(QtGui.QFont.Weight.DemiBold)
        hi_font = QtGui.QFont("Noto Sans", int(15 * scale))
        hi_font.setWeight(QtGui.QFont.Weight.DemiBold)
        lo_font = QtGui.QFont("Noto Sans", int(13 * scale))

        for i, day in enumerate(days):
            col_x = card_rect.left() + pad + i * col_w
            painter.setFont(day_font)
            painter.setPen(QtGui.QColor(255, 255, 255, 195))
            painter.drawText(
                QtCore.QRectF(col_x, div_y + 10 * scale, col_w, 22 * scale),
                QtCore.Qt.AlignmentFlag.AlignCenter,
                day.day_name.upper(),
            )

            f_icon_s = 32 * scale
            f_icon_rect = QtCore.QRectF(
                col_x + (col_w - f_icon_s) / 2,
                div_y + 35 * scale,
                f_icon_s,
                f_icon_s,
            )
            draw_weather_icon(painter, f_icon_rect, day.icon)

            painter.setFont(hi_font)
            painter.setPen(QtGui.QColor(255, 255, 255, 245))
            painter.drawText(
                QtCore.QRectF(col_x, div_y + 70 * scale, col_w, 22 * scale),
                QtCore.Qt.AlignmentFlag.AlignCenter,
                f"{day.temp_max}°",
            )

            painter.setFont(lo_font)
            painter.setPen(QtGui.QColor(255, 255, 255, 150))
            painter.drawText(
                QtCore.QRectF(col_x, div_y + 94 * scale, col_w, 20 * scale),
                QtCore.Qt.AlignmentFlag.AlignCenter,
                f"{day.temp_min}°",
            )


def is_thunderbolt_screen(name: str, model: str = "", manufacturer: str = "") -> bool:
    """Return True if a display connector/metadata looks like a Thunderbolt / USB-C DP display."""
    if name.upper().startswith("DP-"):
        return True
    blob = f"{name} {model} {manufacturer}".lower()
    return "thunderbolt" in blob


def pick_target_screen(
    app: QtWidgets.QApplication,
    requested: int | None,
    screen_name: str = "",
    thunderbolt_only: bool = False,
) -> QtGui.QScreen | None:
    """Pick target display: explicit index/name, Thunderbolt-only if enabled, else secondary monitor."""
    screens = app.screens()
    if not screens:
        return None
    if requested is not None and 0 <= requested < len(screens):
        return screens[requested]
    if screen_name:
        return next((s for s in screens if s.name() == screen_name), None)

    primary = app.primaryScreen()
    if thunderbolt_only:
        tb_screens = [s for s in screens if is_thunderbolt_screen(s.name(), s.model(), s.manufacturer())]
        if not tb_screens:
            return None
        return next((s for s in tb_screens if s != primary), tb_screens[0])

    return next((s for s in screens if s != primary), screens[0])


def main() -> int:
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    parser = argparse.ArgumentParser(description="Immich digital photo frame with weather & clock")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help="Path to config.json")
    parser.add_argument("--screen", type=int, default=None, help="Monitor index (0=primary, 1=second)")
    parser.add_argument("--windowed", action="store_true", help="Run in a regular window instead of fullscreen")
    args = parser.parse_args()

    cfg = load_config(args.config)
    app = QtWidgets.QApplication(sys.argv)
    req_idx = args.screen if args.screen is not None else cfg.get("screen")
    req_name = str(cfg.get("screen_name") or "").strip()
    tb_only = bool(cfg.get("thunderbolt_only", False))

    screen = pick_target_screen(app, req_idx, req_name, thunderbolt_only=tb_only)
    win = PhotoFrameWindow(
        cfg,
        target_screen_name=screen.name() if screen else "",
        windowed=args.windowed,
        config_path=args.config,
    )

    if args.windowed:
        win.resize(1280, 720)
        win.show()
    else:
        win.attach_to_screen(screen)

        def on_screens_changed(_screen: QtGui.QScreen | None = None) -> None:
            win.attach_to_screen(pick_target_screen(app, req_idx, req_name, thunderbolt_only=tb_only))

        app.screenAdded.connect(on_screens_changed)
        app.screenRemoved.connect(on_screens_changed)

    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
