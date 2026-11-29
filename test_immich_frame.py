"""Unit tests for immich_frame pure helpers."""

import json
import os
import tempfile
from datetime import datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import immich_frame as frame


def test_load_config_creates_template_and_applies_env() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        cfg_path = Path(tmp) / "sub" / "config.json"
        with patch.dict(os.environ, {"IMMICH_URL": "http://127.0.0.1:2283/", "IMMICH_API_KEY": "secret123"}):
            cfg = frame.load_config(cfg_path)
        assert cfg_path.exists()
        assert cfg["immich_url"] == "http://127.0.0.1:2283"
        assert cfg["immich_api_key"] == "secret123"
        saved = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert saved["interval_seconds"] == 10


def test_parse_open_meteo_next_five_days() -> None:
    payload = {
        "current": {"temperature_2m": 24.6, "weather_code": 2},
        "daily": {
            "time": ["2026-11-27", "2026-11-28", "2026-11-29", "2026-11-30", "2026-12-01", "2026-12-02"],
            "weather_code": [0, 1, 61, 3, 95, 71],
            "temperature_2m_max": [26.1, 27.4, 22.8, 23.0, 21.2, 18.9],
            "temperature_2m_min": [16.2, 17.1, 15.0, 14.4, 13.8, 11.2],
            "precipitation_probability_max": [40, 10, 80, 20, 90, 50],
        },
    }
    w = frame.parse_open_meteo(payload, "Kyoto")
    assert w.city == "Kyoto"
    assert w.temp == 25
    assert w.condition == "Partly Cloudy"
    assert w.icon == "partly"
    assert w.summary == "Clear today · High 26° Low 16° · 40% rain"
    assert len(w.forecast) == 5
    assert [d.day_name for d in w.forecast] == ["Sat", "Sun", "Mon", "Tue", "Wed"]
    assert w.forecast[1].icon == "rain"
    assert w.forecast[1].temp_max == 23
    assert w.forecast[1].temp_min == 15


def test_extract_asset_ids() -> None:
    assert frame.extract_asset_ids([{"id": "a1"}, {"id": "b2"}, {"nope": 1}]) == ["a1", "b2"]
    assert frame.extract_asset_ids({"error": "bad"}) == []


def test_face_focal_point_and_crop_origin() -> None:
    meta = {
        "people": [
            {
                "faces": [
                    {
                        "imageWidth": 1000,
                        "imageHeight": 1000,
                        "boundingBoxX1": 200,
                        "boundingBoxY1": 100,
                        "boundingBoxX2": 400,
                        "boundingBoxY2": 300,
                    }
                ]
            }
        ]
    }
    pt = frame.extract_face_focal_point(meta)
    assert pt == (0.3, 0.2)
    assert frame.extract_face_focal_point({"people": []}) is None
    # Upper-third fallback when focal_point is None:
    x, y = frame.compute_crop_origin(1920, 1440, 1920, 1080, None)
    assert x == 0 and y < (1440 - 1080) // 2


def test_caption_and_night_hours() -> None:
    cap = frame.extract_photo_caption({"exifInfo": {"city": "Kyoto", "dateTimeOriginal": "2024-05-14T10:00:00Z"}})
    assert cap == "KYOTO • MAY 2024"
    assert frame.extract_photo_caption({}) == ""
    assert frame.is_night_hours(dt_time(23, 30), "23:00", "07:00") is True
    assert frame.is_night_hours(dt_time(6, 59), "23:00", "07:00") is True
    assert frame.is_night_hours(dt_time(12, 0), "23:00", "07:00") is False
    assert frame.is_thunderbolt_screen("DP-2") is True
    assert frame.is_thunderbolt_screen("HDMI-A-2") is False
    assert frame.is_thunderbolt_screen("USB-C", model="Thunderbolt Display") is True


def test_sunrise_sunset_day_night() -> None:
    payload = {
        "current": {"temperature_2m": 22.0, "weather_code": 0},
        "daily": {
            "time": ["2026-11-27", "2026-11-28"],
            "weather_code": [0, 0],
            "temperature_2m_max": [27.0, 28.0],
            "temperature_2m_min": [16.0, 17.0],
            "sunrise": ["2026-11-27T06:24", "2026-11-28T06:25"],
            "sunset": ["2026-11-27T17:50", "2026-11-28T17:50"],
        },
    }
    w = frame.parse_open_meteo(payload, "Reykjavik")
    assert w.sunrise == dt_time(6, 24)
    assert w.sunset == dt_time(17, 50)
    assert frame.is_weather_night(datetime(2026, 11, 27, 6, 23), w) is True
    assert frame.is_weather_night(datetime(2026, 11, 27, 6, 24), w) is False
    assert frame.is_weather_night(datetime(2026, 11, 27, 17, 49), w) is False
    assert frame.is_weather_night(datetime(2026, 11, 27, 17, 50), w) is True


def test_moon_phase() -> None:
    epoch = datetime(2000, 1, 6, 18, 14, tzinfo=timezone.utc)
    assert abs(frame.compute_moon_phase(epoch)) < 1e-6
    full = epoch + timedelta(days=29.53058867 / 2.0)
    assert abs(frame.compute_moon_phase(full) - 0.5) < 1e-4
    q1 = epoch + timedelta(days=29.53058867 / 4.0)
    assert abs(frame.compute_moon_phase(q1) - 0.25) < 1e-4


def test_real_sky_stars_and_shooting_stars() -> None:
    t0 = datetime(2026, 11, 28, 15, 10, tzinfo=timezone.utc)
    north = frame.project_visible_stars(45.0, 0.0, t0, 1920, 1080)
    south = frame.project_visible_stars(-45.0, 0.0, t0, 1920, 1080)
    assert len(north) >= 15 and len(south) >= 15
    # Polaris is always near 45 deg altitude in northern sky, absent in deep southern sky
    assert any(abs(s[2] - 45.0) < 2.0 for s in north)
    assert not any(abs(s[2] - 45.0) < 2.0 and s[3] == 1.98 for s in south)
    # Shooting stars randomize across epochs
    s1 = frame.shooting_star_state(1, 1920, 1080)
    s2 = frame.shooting_star_state(2, 1920, 1080)
    assert (s1[0], s1[1]) != (s2[0], s2[1])

    # Overhead ADS-B flight parsing: ignores ground/low traffic and sorts closest-first
    payload = {
        "ac": [
            {"flight": "GND1", "alt_baro": "ground", "lat": 13.0, "lon": 77.6},
            {"flight": "FAR99", "t": "B77W", "alt_baro": 36000, "gs": 480.0, "track": 290.0, "lat": 13.4, "lon": 77.9},
            {"flight": "NEAR12 ", "t": "A21N", "alt_baro": 9200, "gs": 280.0, "track": 135.0, "lat": 13.05, "lon": 77.66},
        ]
    }
    flights = frame.parse_adsb_flights(payload, 12.98, 77.64, fetched_mono=10.0)
    assert [f.callsign for f in flights] == ["NEAR12", "FAR99"]
    assert flights[0].ac_type == "A21N" and flights[0].alt_ft == 9200


def test_hover_settings_and_save_config() -> None:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = frame.QtWidgets.QApplication.instance() or frame.QtWidgets.QApplication([])
    assert app is not None
    with tempfile.TemporaryDirectory() as tmp:
        cfg_path = Path(tmp) / "config.json"
        cfg_path.write_text(json.dumps({"immich_api_key": "keep_secret", "weather_effects": True}), encoding="utf-8")
        cfg = frame.load_config(cfg_path)
        win = frame.PhotoFrameWindow(cfg, windowed=True, config_path=cfg_path)
        win._clock_timer.stop()
        win._photo_timer.stop()
        win._kb_timer.stop()
        win._weather_timer.stop()
        win._flight_timer.stop()
        win.resize(1280, 720)
        win._toggle_settings_panel()
        assert win._settings_panel is not None and not win._settings_panel.isHidden()
        win._toggle_option("show_flights")
        assert win._show_flights is False
        win._toggle_option("show_captions")
        assert win._show_captions is False
        saved = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert saved["immich_api_key"] == "keep_secret"
        assert saved["show_flights"] is False
        assert saved["show_captions"] is False
        win._toggle_settings_panel(force_close=True)
        assert win._settings_panel.isHidden()
        win.close()


if __name__ == "__main__":
    test_load_config_creates_template_and_applies_env()
    test_parse_open_meteo_next_five_days()
    test_extract_asset_ids()
    test_face_focal_point_and_crop_origin()
    test_caption_and_night_hours()
    test_sunrise_sunset_day_night()
    test_moon_phase()
    test_real_sky_stars_and_shooting_stars()
    test_hover_settings_and_save_config()
    print("All tests passed.")
