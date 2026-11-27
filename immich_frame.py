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
    )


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
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,sunrise,sunset",
        "timezone": "auto",
        "forecast_days": 6,
    }
    if str(cfg.get("temp_unit", "C")).upper() == "F":
        params["temperature_unit"] = "fahrenheit"
    resp = session.get("https://api.open-meteo.com/v1/forecast", params=params, timeout=10)
    resp.raise_for_status()
    return parse_open_meteo(resp.json(), city)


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


def _build_portrait_backdrops(pixmap: QtGui.QPixmap, target_size: QtCore.QSize) -> tuple[QtGui.QPixmap, QtGui.QPixmap]:
    """Build (blurred_backdrop, crisp_refract_layer) from one 1/4-res cover crop."""
    tw, th = target_size.width(), target_size.height()
    qimg = (
        pixmap.scaled(
            max(1, tw // 4),
            max(1, th // 4),
            QtCore.Qt.AspectRatioMode.KeepAspectRatioByExpanding,
            QtCore.Qt.TransformationMode.SmoothTransformation,
        )
        .toImage()
        .convertToFormat(QtGui.QImage.Format.Format_RGBA8888)
    )
    pil_img = Image.frombytes("RGBA", (qimg.width(), qimg.height()), bytes(qimg.constBits()))

    def to_target_pixmap(img_pil: Image.Image) -> QtGui.QPixmap:
        out_qimg = QtGui.QImage(
            img_pil.tobytes("raw", "RGBA"),
            img_pil.width,
            img_pil.height,
            img_pil.width * 4,
            QtGui.QImage.Format.Format_RGBA8888,
        )
        scaled = QtGui.QPixmap.fromImage(out_qimg).scaled(
            target_size,
            QtCore.Qt.AspectRatioMode.KeepAspectRatioByExpanding,
            QtCore.Qt.TransformationMode.SmoothTransformation,
        )
        bx = max(0, (scaled.width() - tw) // 2)
        by = max(0, (scaled.height() - th) // 2)
        return scaled.copy(bx, by, tw, th)

    blurred = to_target_pixmap(pil_img.filter(ImageFilter.GaussianBlur(radius=22)))
    refract = to_target_pixmap(pil_img.filter(ImageFilter.GaussianBlur(radius=2.2)))
    return blurred, refract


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
        backdrop, refract = _build_portrait_backdrops(pixmap, target_size)

        def tint_layer(src: QtGui.QPixmap, dark_alpha: int) -> QtGui.QPixmap:
            out = QtGui.QPixmap(target_size)
            out.fill(QtGui.QColor("#0B0B0E"))
            p = QtGui.QPainter(out)
            p.drawPixmap(0, 0, src)
            p.fillRect(0, 0, tw, th, QtGui.QColor(0, 0, 0, dark_alpha))
            p.end()
            return out

        bg = tint_layer(backdrop, 120)
        ref_pix = tint_layer(refract, 48)

        fg_raw = pixmap.scaled(
            int(tw * 0.88),
            int(th * 0.80),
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
        fy = (th - fg_raw.height()) // 2 - pad
        return FramedPhoto(backdrop=bg, fg=fg_layer, fg_pos=QtCore.QPoint(fx, fy), refract=ref_pix)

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
_SUN_RAYS_CACHE: QtGui.QPixmap | None = None
_MOON_CACHE: dict[int, QtGui.QPixmap] = {}
_MOON_SURFACE: tuple[bytes, bytes] | None = None
_DROPLET_SPRITES: list[QtGui.QPixmap] | None = None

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


def _get_sun_rays_pixmap() -> QtGui.QPixmap:
    """Pre-render soft, Gaussian-blurred diagonal volumetric sunbeams with radial fadeout."""
    global _SUN_RAYS_CACHE
    if _SUN_RAYS_CACHE is not None:
        return _SUN_RAYS_CACHE
    sw, sh = 480, 270
    img = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    sx, sy = int(sw * 0.90), int(sh * 0.04)
    for angle, spread, alpha in ((0.48, 0.09, 95), (0.74, 0.11, 78), (1.00, 0.08, 60)):
        blen = sw * 0.78
        p2 = (int(sx - math.cos(angle - spread) * blen), int(sy + math.sin(angle - spread) * blen))
        p3 = (int(sx - math.cos(angle + spread) * blen), int(sy + math.sin(angle + spread) * blen))
        draw.polygon([(sx, sy), p2, p3], fill=(255, 224, 155, alpha))
    blurred = img.filter(ImageFilter.GaussianBlur(radius=22))
    qimg = QtGui.QImage(blurred.tobytes("raw", "RGBA"), sw, sh, sw * 4, QtGui.QImage.Format.Format_RGBA8888)
    pix = QtGui.QPixmap.fromImage(qimg)

    # Radial fadeout so beams dissolve smoothly without ever hitting the canvas edge.
    mp = QtGui.QPainter(pix)
    mp.setCompositionMode(QtGui.QPainter.CompositionMode.CompositionMode_DestinationIn)
    fade = QtGui.QRadialGradient(sx, sy, sw * 0.72)
    fade.setColorAt(0.0, QtGui.QColor(0, 0, 0, 255))
    fade.setColorAt(0.55, QtGui.QColor(0, 0, 0, 140))
    fade.setColorAt(1.0, QtGui.QColor(0, 0, 0, 0))
    mp.fillRect(0, 0, sw, sh, fade)
    mp.end()

    _SUN_RAYS_CACHE = pix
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
) -> None:
    """Draw generative, layered atmospheric weather effects behind the photo."""
    painter.save()
    painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QtGui.QPainter.RenderHint.SmoothPixmapTransform, True)
    scale_h = h / 1080.0

    def draw_soft_orb(cx: float, cy: float, r: float, color: QtGui.QColor) -> None:
        g = QtGui.QRadialGradient(cx, cy, r)
        g.setColorAt(0.0, color)
        g.setColorAt(0.5, QtGui.QColor(color.red(), color.green(), color.blue(), int(color.alpha() * 0.42)))
        g.setColorAt(1.0, QtGui.QColor(color.red(), color.green(), color.blue(), 0))
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(g)
        painter.drawEllipse(QtCore.QPointF(cx, cy), r, r)

    def draw_sun_glow(strength: float = 1.0) -> None:
        pulse = 0.88 + 0.12 * math.sin(t * 0.55)
        sx, sy = w * 0.90, h * 0.04
        painter.save()
        painter.setOpacity(0.55 * pulse * strength)
        painter.drawPixmap(0, 0, w, h, _get_sun_rays_pixmap())
        painter.restore()
        draw_soft_orb(sx, sy, max(w, h) * 0.46, QtGui.QColor(255, 220, 142, int(85 * pulse * strength)))
        for dist, r, alpha in ((0.20, 38, 22), (0.34, 22, 26), (0.46, 56, 14)):
            bx = sx + (w * 0.5 - sx) * dist
            by = sy + (h * 0.5 - sy) * dist
            draw_soft_orb(bx, by, r * scale_h, QtGui.QColor(255, 234, 185, int(alpha * pulse * strength)))

    def draw_stars(count: int = 85, opacity: float = 1.0, with_moon: bool = True) -> None:
        sky = QtGui.QLinearGradient(0, 0, 0, h * 0.56)
        sky.setColorAt(0.0, QtGui.QColor(6, 12, 34, int(98 * opacity)))
        sky.setColorAt(1.0, QtGui.QColor(6, 12, 34, 0))
        painter.fillRect(0, 0, w, int(h * 0.56), sky)

        for idx, (u, v, speed, sz) in enumerate(_EFFECT_SEEDS[:count]):
            twinkle = 0.30 + 0.70 * (0.5 + 0.5 * math.sin(t * (1.2 + speed * 2.2) + u * 23.0))
            sx, sy = u * w, v * h * 0.68
            r = (1.2 + 1.6 * sz) * scale_h
            alpha = int(235 * twinkle * opacity)
            if idx < 14:
                draw_soft_orb(sx, sy, r * 3.2, QtGui.QColor(215, 232, 255, int(alpha * 0.40)))
            painter.setPen(QtCore.Qt.PenStyle.NoPen)
            painter.setBrush(QtGui.QColor(248, 250, 255, alpha))
            painter.drawEllipse(QtCore.QPointF(sx, sy), r, r)
            if idx < 10 and opacity > 0.6:
                arm = (6.5 + 4.5 * sz) * scale_h * twinkle
                painter.setPen(QtGui.QPen(QtGui.QColor(255, 252, 240, int(alpha * 0.72)), 1.1 * scale_h))
                painter.drawLine(QtCore.QPointF(sx - arm, sy), QtCore.QPointF(sx + arm, sy))
                painter.drawLine(QtCore.QPointF(sx, sy - arm), QtCore.QPointF(sx, sy + arm))

        if opacity > 0.7:
            cycle = t % 12.0
            if cycle < 0.75:
                p = cycle / 0.75
                sx = w * (0.28 - 0.18 * p)
                sy = h * (0.06 + 0.14 * p)
                alpha = int(220 * math.sin(p * math.pi))
                grad = QtGui.QLinearGradient(sx, sy, sx + 75 * scale_h, sy - 38 * scale_h)
                grad.setColorAt(0.0, QtGui.QColor(255, 252, 245, alpha))
                grad.setColorAt(1.0, QtGui.QColor(255, 252, 245, 0))
                pen = QtGui.QPen(QtGui.QBrush(grad), 2.0 * scale_h)
                pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
                painter.setPen(pen)
                painter.drawLine(QtCore.QPointF(sx, sy), QtCore.QPointF(sx + 75 * scale_h, sy - 38 * scale_h))

        # Drawn after stars (so stars stay behind the solid moon disc) and before clouds.
        if with_moon:
            phase = compute_moon_phase()
            illum_frac = 0.5 * (1.0 - math.cos(phase * 2.0 * math.pi))
            mx, my = w * 0.89, h * 0.14
            draw_soft_orb(
                mx,
                my,
                max(w, h) * (0.14 + 0.16 * illum_frac),
                QtGui.QColor(185, 212, 255, int((24 + 46 * illum_frac) * opacity)),
            )
            moon_d = 148.0 * scale_h
            moon_pix = _get_moon_pixmap(phase)
            painter.save()
            painter.setOpacity(opacity)
            painter.drawPixmap(int(mx - moon_d / 2), int(my - moon_d / 2), int(moon_d), int(moon_d), moon_pix)
            painter.restore()

    def draw_clouds(density: str = "full", storm: bool = False) -> None:
        if density == "partly":
            slots = (
                (0.10, 0.03, 0.36, 10.0, 0.58),
                (0.42, 0.10, 0.34, 14.0, 0.64),
                (0.72, 0.02, 0.32, 8.5, 0.48),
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

        for slot, (sx, yf, wf, spd, op) in enumerate(slots):
            cw = int(w * wf)
            ch = int(cw * (240.0 / 560.0))
            span = w + cw + 160
            total = sx * span + t * spd
            cycle = int(total // span)
            cx = int((total % span) - cw - 80)
            cy = int(h * yf + math.sin(t * 0.22 + slot) * 4.0)
            sp = _get_cloud_for_slot(slot, cycle, storm=(storm or is_night))
            painter.save()
            painter.setOpacity(op * (0.72 if is_night and not storm else 1.0))
            painter.drawPixmap(cx, cy, cw, ch, sp)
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

        # Realistic Heartfelt-style water beads on glass (inverted lens refraction + pinned wake beads, no tail lines)
        drop_sprites = _get_droplet_sprites()
        painter.save()
        painter.setRenderHint(QtGui.QPainter.RenderHint.SmoothPixmapTransform, True)
        base_op = painter.opacity()
        ref_brush = QtGui.QBrush(backdrop) if (backdrop is not None and not backdrop.isNull()) else None

        def draw_water_bead(cx: float, cy: float, dw: float, variant_idx: int, op: float = 1.0) -> None:
            dh = dw * 1.125
            painter.setOpacity(base_op * op)
            if ref_brush is not None and dw >= 5.5:
                # Wide-angle convex ball lens compresses & inverts surrounding sky/ground colors inside the bead
                xf = QtGui.QTransform()
                xf.translate(cx, cy)
                xf.scale(-0.22, -0.22)
                xf.translate(-cx, -cy)
                ref_brush.setTransform(xf)
                painter.setPen(QtCore.Qt.PenStyle.NoPen)
                painter.setBrush(ref_brush)
                painter.drawEllipse(QtCore.QRectF(cx - dw * 0.32, cy - dh * 0.32, dw * 0.64, dh * 0.64))
            sp = drop_sprites[variant_idx % len(drop_sprites)]
            painter.drawPixmap(QtCore.QRectF(cx - dw / 2, cy - dh / 2, dw, dh), sp, QtCore.QRectF(sp.rect()))

        # Layer 1: Static condensation mist + clinging beads across the glass
        mist_count = 45 if intensity == "light" else (85 if intensity == "normal" else 120)
        for idx, (u, v, _spd, sz) in enumerate(_EFFECT_SEEDS[50 : 50 + mist_count]):
            bw = (5.0 + 9.0 * (sz ** 1.35)) * scale_h
            draw_water_bead(u * w, v * h, bw, idx, op=0.86)

        # Layer 2: Stick-slip rolling raindrops distributed cleanly on left/right window flanks + full pane
        roller_count = 8 if intensity == "light" else (14 if intensity == "normal" else 20)
        r_mult = 1.30 if (is_storm or intensity == "heavy") else (0.78 if intensity == "light" else 1.0)
        for idx, (u, v, speed, sz) in enumerate(_EFFECT_SEEDS[:roller_count]):
            # Spread rollers cleanly across left (0.04..0.30) and right (0.70..0.96) visible flanks plus center
            flank = idx % 5
            if flank in (0, 1):
                col_u = 0.04 + (u * 0.26)
            elif flank in (2, 3):
                col_u = 0.70 + (u * 0.26)
            else:
                col_u = 0.32 + (u * 0.36)
            spd = (0.018 + 0.022 * sz) * speed * r_mult
            # Realistic stick-slip motion down a fixed slightly meandering track
            prog = (v + t * spd + 0.012 * math.sin(t * 1.8 + idx * 2.1)) % 1.24 - 0.10
            dx = (col_u + 0.004 * math.sin(prog * 15.0 + idx * 3.1)) * w
            dy = prog * h
            dw = (17.5 + 12.5 * sz) * scale_h

            # Fixed vertical positions along the glass where detached wake beads cling and fade after the drop passes
            for k in range(10):
                sv = (k + 0.25 + 0.5 * _EFFECT_SEEDS[80 + (idx * 7 + k) % 100][0]) / 10.0
                age = prog - sv
                if age < 0.0:
                    age += 1.24
                if 0.018 < age < 0.38:
                    fade = 1.0 - (age - 0.018) / 0.362
                    sx = (col_u + 0.004 * math.sin(sv * 15.0 + idx * 3.1)) * w
                    sy = sv * h
                    sbw = dw * (0.28 + 0.12 * ((k + idx) % 3) * 0.5) * (0.55 + 0.45 * fade)
                    draw_water_bead(sx, sy, sbw, idx + k, op=fade * 0.85)

            draw_water_bead(dx, dy, dw, idx, op=1.0)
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
    elif kind == "sun":
        if is_night:
            draw_stars(count=85, opacity=1.0, with_moon=True)
        else:
            draw_sun_glow(strength=1.0)
    elif kind == "partly":
        if is_night:
            draw_stars(count=60, opacity=0.85, with_moon=True)
        else:
            draw_sun_glow(strength=0.68)
        draw_clouds(density="partly", storm=False)
    else:
        if is_night:
            draw_stars(count=35, opacity=0.48, with_moon=True)
        draw_clouds(density="full", storm=False)

    painter.restore()


def draw_weather_icon(painter: QtGui.QPainter, rect: QtCore.QRectF, kind: str) -> None:
    """Draw a minimalist Apple-style vector weather icon inside rect."""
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

    def draw_cloud(c_cx: float, c_cy: float, w: float, alpha: int = 245) -> None:
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(QtGui.QColor(255, 255, 255, alpha))
        h = w * 0.42
        base = QtCore.QRectF(c_cx - w * 0.45, c_cy - h * 0.1, w * 0.9, h * 0.72)
        painter.drawRoundedRect(base, h * 0.36, h * 0.36)
        painter.drawEllipse(QtCore.QPointF(c_cx - w * 0.14, c_cy - h * 0.16), w * 0.22, w * 0.22)
        painter.drawEllipse(QtCore.QPointF(c_cx + w * 0.15, c_cy - h * 0.05), w * 0.17, w * 0.17)

    if kind == "sun":
        draw_sun(cx, cy, s * 0.23)
    elif kind == "partly":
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
    status_ready = QtCore.Signal(str)

    def __init__(self, cfg: dict[str, Any], target_screen_name: str = "", windowed: bool = False) -> None:
        super().__init__()
        self.cfg = cfg
        self._target_screen_name = target_screen_name
        self._windowed = windowed
        self._night_mode = False
        self._output_disabled = False
        self._weather_effects = bool(cfg.get("weather_effects", True))
        self._demo_idx = -1
        self._demo_toast_timer = QtCore.QTimer(self)
        self._demo_toast_timer.setSingleShot(True)
        self._demo_toast_timer.timeout.connect(self._clear_demo_toast)
        self.setWindowTitle("Immich Frame")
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
        self._weather_timer.start(5 * 60 * 1000)

        if not self._immich:
            self._status_msg = (
                f"Set immich_api_key in {DEFAULT_CONFIG_PATH} (or IMMICH_API_KEY env var) to load photos"
            )
        elif not self._is_night_now():
            self.request_next_photo()

        if not self._is_night_now():
            self.request_weather()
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

    def keyPressEvent(self, event: QtGui.QKeyEvent) -> None:
        key = event.key()
        if key in (QtCore.Qt.Key.Key_Escape, QtCore.Qt.Key.Key_Q):
            QtWidgets.QApplication.quit()
        elif key in (QtCore.Qt.Key.Key_Right, QtCore.Qt.Key.Key_Space):
            self.request_next_photo()
        elif key == QtCore.Qt.Key.Key_W:
            self._weather_effects = not self._weather_effects
            self.update()
        elif key == QtCore.Qt.Key.Key_Period:
            self.cycle_weather_demo()
        elif key == QtCore.Qt.Key.Key_F:
            if self.isFullScreen():
                self.showNormal()
            else:
                self.showFullScreen()

    def resizeEvent(self, event: QtGui.QResizeEvent) -> None:
        super().resizeEvent(event)
        self._rebuild_scaled_cache()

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
        if self._status_msg.startswith("Weather: "):
            self._status_msg = ""
            self.update()

    @QtCore.Slot(str)
    def _on_status_ready(self, msg: str) -> None:
        self._status_msg = msg
        self.update()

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
        now_t = time_mod.monotonic()
        painter.fillRect(0, 0, w, h, QtGui.QColor("#0B0B0E"))
        p = self._fade_progress if (self._scaled_next is not None and self._fade_progress > 0.0) else 0.0

        def draw_backdrop(framed: FramedPhoto, apply_kb: bool) -> None:
            painter.save()
            painter.setRenderHint(QtGui.QPainter.RenderHint.SmoothPixmapTransform, True)
            if apply_kb and framed.fg is None:
                elapsed = max(0.0, now_t - self._photo_shown_at)
                t = min(1.0, elapsed / max(1.0, self._interval_ms / 1000.0))
                zoom = 1.015 + 0.03 * t
                pan_x = self._pan_dir * (t - 0.5) * w * 0.025
                painter.translate(w / 2.0 + pan_x, h / 2.0)
                painter.scale(zoom, zoom)
                painter.translate(-w / 2.0, -h / 2.0)
            painter.drawPixmap(0, 0, framed.backdrop)
            if is_night and framed.fg is not None:
                # Darken blurred surround at night without dimming the foreground photo or weather.
                painter.fillRect(0, 0, w, h, QtGui.QColor(4, 8, 18, 100))
            painter.restore()

        def draw_live_weather(refract_pix: QtGui.QPixmap | None = None) -> None:
            if demo is not None:
                draw_weather_effects(painter, w, h, demo[0], demo[1], now_t, demo[2], backdrop=refract_pix)
            elif self._weather_effects and self._weather is not None:
                draw_weather_effects(
                    painter,
                    w,
                    h,
                    self._weather.icon,
                    is_night,
                    now_t,
                    infer_weather_intensity(self._weather.condition),
                    backdrop=refract_pix,
                )

        if p == 0.0 or self._scaled_next is None:
            if self._scaled_current is not None:
                draw_backdrop(self._scaled_current, apply_kb=True)
                if self._scaled_current.fg is not None:
                    draw_live_weather(self._scaled_current.refract or self._scaled_current.backdrop)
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
                ref_pix = (
                    (self._scaled_next.refract or self._scaled_next.backdrop)
                    if self._scaled_next.fg is not None
                    else (self._scaled_current.refract or self._scaled_current.backdrop if self._scaled_current else None)
                )
                draw_live_weather(ref_pix)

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

        if self._caption_current:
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
        if self._weather is not None:
            self._draw_weather_card(painter, w, h, margin_x, margin_y, scale, self._weather)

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
    ) -> None:
        card_w = int(490 * scale)
        card_h = int(228 * scale)
        pad = int(26 * scale)
        card_rect = QtCore.QRectF(w - margin_x - card_w, h - margin_y - card_h, card_w, card_h)

        # Translucent dark glass card
        painter.setPen(QtGui.QPen(QtGui.QColor(255, 255, 255, 45), 1.2))
        painter.setBrush(QtGui.QColor(16, 18, 24, 155))
        painter.drawRoundedRect(card_rect, 26 * scale, 26 * scale)

        # Top row: current weather icon + temp + condition/city
        icon_size = 58 * scale
        icon_rect = QtCore.QRectF(card_rect.left() + pad, card_rect.top() + pad - 2 * scale, icon_size, icon_size)
        draw_weather_icon(painter, icon_rect, weather.icon)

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
        painter.drawText(
            QtCore.QRectF(meta_x, card_rect.top() + pad + 26 * scale, meta_w, 24 * scale),
            QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignVCenter,
            weather.condition,
        )

        # Hairline divider
        div_y = card_rect.top() + pad + 68 * scale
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
    win = PhotoFrameWindow(cfg, target_screen_name=screen.name() if screen else "", windowed=args.windowed)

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
