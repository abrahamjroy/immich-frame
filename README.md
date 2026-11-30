<div align="center">

# Immich Photo Frame

**Turn any secondary monitor into a clean digital photo frame powered by your self-hosted [Immich](https://immich.app/) library — with live 5-day weather, real lunar phases, and animated ambient weather effects.**

[![Platforms](https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-blue)](#quick-setup)
[![Python](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)](#run-from-source)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

<br/>

<img src="docs/assets/demo-wave-transition.gif" alt="Turbulent wave transition demo" width="48%" />
<img src="docs/assets/demo-rain-window.gif" alt="Rainy window droplets & volumetric clouds demo" width="48%" />

</div>

---

## Highlights

- **Clean Ambient HUD**: Large 12-hour clock, date, subtle `CITY • MONTH YEAR` photo caption, and a translucent 5-day forecast card with day/night weather icons and a one-line daily summary powered by Open-Meteo (no weather API key needed).
- **Smart Photo Framing**:
  - **Landscape photos** render full-bleed with subtle Ken Burns pan/zoom and Immich face-aware / upper-third cropping.
  - **Portrait photos** render uncropped and centered with rounded corners and soft drop shadows over a **live 6-phase time-of-day sky** (dawn, morning, noon, evening, dusk, night) synced to local sunrise and sunset.
- **Turbulent Liquid Wave Transitions**: Smooth right-to-left organic wavefront with optical refraction along the crest, backed by 1-photo background prefetching.
- **Behind-the-Photo Sky & Weather Animations**:
  - **Refractive Rainy Window**: Glass-window droplet physics with drop coalescence, trail shedding, wiped condensation tracks, optical ball-lens refraction of the live sky, volumetric clouds, lightning storms, layered snow, and fog.
  - **Live Real Sky & Moving Sun / Moon**: Sun traverses dawn → morning → noon → evening with dynamic rotating crepuscular rays; the cratered moon arcs across the night sky with its real lunar phase; 47 J2000 bright stars + meteors shine behind clouds that periodically drift across to occlude both sun and moon.
  - **Live Overhead Flights & Contrails**: Polls public ADS-B traffic (`api.adsb.lol`, no API key required) within visual range (`15 NM`), rendering planes weaving between cloud layers with wispy expanding twin contrails, night nav/beacon/strobe lights, and subtle top-left callsigns.
- **Hidden Hover-Only Quick Settings**: Move your cursor into the top-right corner to reveal a subtle frosted-glass `⚙` button with live toggles (`Weather & Sky`, `Overhead Flights`, `Forecast Card`, `Photo Captions`, `Favorites Only`), `Slide Interval`, `°C`/`°F`, `Sky Preview`, inline `Location` (`City / Auto` or `lat, lon`), and quick actions—persisted automatically to `config.json`.
- **Smart Night Off**: Automatically switches off / blacks out the secondary display on your configured schedule (including per-output power-off via `kscreen-doctor` on KDE Wayland).

---

## Screenshots

| Full-Bleed Landscape | Rainy Window & Volumetric Clouds |
| :---: | :---: |
| <img src="docs/assets/shot-landscape.png" alt="Full-bleed landscape" width="100%" /> | <img src="docs/assets/shot-portrait-rain.png" alt="Rainy window droplets behind portrait photo" width="100%" /> |
| **Starry Night & Real Lunar Phase** | **Right-to-Left Liquid Wave Transition** |
| <img src="docs/assets/shot-portrait-night.png" alt="Night moon and stars behind portrait photo" width="100%" /> | <img src="docs/assets/shot-wave-transition.png" alt="Turbulent wave transition" width="100%" /> |

---

## Quick Setup

Pick your operating system below for step-by-step installation and auto-start instructions.

<details open>
<summary><b>🪟 Windows (PC)</b> — Prebuilt <code>.exe</code> or Python</summary>

1. **Download**: Grab `immich-frame-windows-x86_64.zip` from [**Releases**](../../releases), extract `immich-frame.exe`, and double-click it once to generate your config template.
   *(Or run from source with Python 3.10+: `pip install -r requirements.txt && python immich_frame.py`)*
2. **Add your Immich API key**: Open `%USERPROFILE%\.config\immich-frame\config.json` in Notepad and paste your key (see [Getting an Immich API Key](#getting-an-immich-api-key)).
3. **Launch**: Run `immich-frame.exe` — it automatically opens fullscreen on your secondary monitor (`screens[1]`).
4. **Auto-start on login (optional)**:
   - Press `Win + R`, type `shell:startup`, and press Enter.
   - Right-click inside the Startup folder → **New → Shortcut** → point to `immich-frame.exe`.

</details>

<details>
<summary><b>🍎 macOS</b> — Prebuilt <code>.app</code> or Python</summary>

1. **Download**: Grab `immich-frame-macos-arm64.zip` from [**Releases**](../../releases) and unzip `Immich Frame.app` into `/Applications`.
   - Because the app bundle is unsigned, allow it once in Terminal:
     ```bash
     xattr -cr "/Applications/Immich Frame.app"
     ```
   *(Or run from source with Python 3.10+: `pip3 install -r requirements.txt && python3 immich_frame.py`)*
2. **Configure**: Run it once to create `~/.config/immich-frame/config.json`, then add your `immich_url` and `immich_api_key`.
3. **Auto-start on login (optional)**:
   - Open **System Settings → General → Login Items → Open at Login → `+`** and select **Immich Frame.app**.

</details>

<details>
<summary><b>🐧 Linux</b> — Prebuilt binary or Python (KDE / GNOME / X11 / Wayland)</summary>

1. **Download**: Grab `immich-frame-linux-x86_64.tar.gz` from [**Releases**](../../releases) and extract it:
   ```bash
   tar -xzf immich-frame-linux-x86_64.tar.gz
   chmod +x immich-frame
   ./immich-frame
   ```
   *(Or run from source with Python 3.10+: `pip install -r requirements.txt && python3 immich_frame.py`)*
2. **Configure**: Edit `~/.config/immich-frame/config.json` with your `immich_url` and `immich_api_key`.
3. **Auto-start on login (optional)**: Create `~/.config/autostart/immich-frame.desktop`:
   ```ini
   [Desktop Entry]
   Type=Application
   Name=Immich Photo Frame
   Exec=/path/to/immich-frame
   Terminal=false
   ```
4. **KDE Wayland bonus features**:
   - Set `"night_power_off": true` to automatically disable/re-enable the secondary display output via `kscreen-doctor` during night hours.
   - Set `"thunderbolt_only": true` if you only want the frame to appear when your `DP-*` / Thunderbolt display is plugged in.

</details>

---

## Getting an Immich API Key

1. Open your Immich web UI → click your profile picture → **Account Settings**.
2. Go to **API Keys → New API Key**.
3. Copy the generated key and paste it into `immich_api_key` in `~/.config/immich-frame/config.json`.

---

## Configuration

<details>
<summary><b>Click to expand all <code>config.json</code> &amp; environment variable options</b></summary>

Config path: `~/.config/immich-frame/config.json` (`%USERPROFILE%\.config\immich-frame\config.json` on Windows).

```json
{
  "immich_url": "http://localhost:2283",
  "immich_api_key": "YOUR_API_KEY",
  "interval_seconds": 10,
  "city": "",
  "lat": null,
  "lon": null,
  "temp_unit": "C",
  "screen": null,
  "screen_name": "",
  "thunderbolt_only": false,
  "favorites_only": false,
  "album_id": "",
  "night_start": "23:30",
  "night_end": "07:00",
  "night_power_off": true,
  "weather_effects": true,
  "show_flights": true,
  "show_weather_card": true,
  "show_captions": true
}
```

| Key | Default | Description |
|---|---|---|
| `immich_url` | `"http://localhost:2283"` | Base URL of your Immich server (`IMMICH_URL`) |
| `immich_api_key` | `""` | Your Immich API key (`IMMICH_API_KEY`) |
| `interval_seconds` | `10` | Seconds per photo (`FRAME_INTERVAL`) |
| `city` | `""` | Optional city name for Open-Meteo geocoding (`FRAME_CITY`); auto-detected by IP if empty |
| `lat` / `lon` | `null` | Exact coordinates (`FRAME_LAT` / `FRAME_LON`) |
| `temp_unit` | `"C"` | `"C"` for Celsius or `"F"` for Fahrenheit |
| `screen` | `null` | Monitor index override (`0` = primary, `1` = secondary, `FRAME_SCREEN`) |
| `screen_name` | `""` | Exact OS connector name (e.g. `"DP-2"`, `"HDMI-A-1"`) |
| `thunderbolt_only` | `false` | If `true`, only displays on `DP-*` / Thunderbolt displays and hides when unplugged |
| `favorites_only` | `false` | Show only favorite photos from Immich |
| `album_id` | `""` | Shuffle photos from a specific Immich album UUID |
| `night_start` / `night_end` | `"23:30"` / `"07:00"` | Night schedule (`HH:MM`) to switch off / black out the display |
| `night_power_off` | `true` | On KDE Wayland, powers off the secondary output via `kscreen-doctor`; falls back to pure black elsewhere |
| `weather_effects` | `true` | Enable animated weather, stars, moon, and sky effects behind portrait photos |
| `show_flights` | `true` | Show live overhead aircraft within `15 NM` with contrails and top-left callsigns |
| `show_weather_card` | `true` | Show the bottom-right 5-day forecast card |
| `show_captions` | `true` | Show `CITY • MONTH YEAR` photo captions above the date |

</details>

---

## Controls & CLI Flags

| Control | Action |
|---|---|
| **Hover top-right corner** | Reveals the hidden `⚙` Quick Settings menu (auto-hides on mouse leave) |
| `Space` / `→` | Skip to next photo |
| `.` *(period)* | Cycle through all 12 weather animation demos (`Sunny`, `Clear Night`, `Partly Cloudy`, `Overcast`, `Fog`, `Light Drizzle`, `Rain`, `Heavy Rain`, `Thunderstorm`, `Light Snow`, `Heavy Snow`) and return to `Live` |
| `W` | Toggle animated weather effects on/off |
| `F` | Toggle fullscreen / windowed |
| `Esc` / `Q` | Quit |

CLI flags: `--windowed`, `--screen N`, `--config /path/to/config.json`.

---

## Run from Source

```bash
git clone https://github.com/abrahamjroy/immich-frame.git
cd immich-frame
pip install -r requirements.txt
python immich_frame.py
```

Or install as a package:

```bash
pip install .
immich-frame
```

## License

[MIT](LICENSE)
