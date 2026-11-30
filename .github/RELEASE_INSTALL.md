## How to Install

### Windows
1. Download **`immich-frame-windows-x86_64.zip`** below and extract `immich-frame.exe`.
2. Double-click `immich-frame.exe` once to generate your config file at `%USERPROFILE%\.config\immich-frame\config.json`.
3. Open `config.json` in Notepad and set your `immich_url` and `immich_api_key` *(Immich web UI → Profile → Account Settings → API Keys → New API Key)*.
4. Launch `immich-frame.exe` (opens fullscreen on your second monitor).  
   *Optional autostart:* press `Win + R` → `shell:startup` → add a shortcut to `immich-frame.exe`.

### macOS (Apple Silicon)
1. Download **`immich-frame-macos-arm64.zip`**, unzip, and drag **`Immich Frame.app`** to `/Applications`.
2. Since the bundle is unsigned, run once in Terminal:
   ```bash
   xattr -cr "/Applications/Immich Frame.app"
   ```
3. Open the app once to create `~/.config/immich-frame/config.json`, then add your `immich_url` and `immich_api_key`.  
   *Optional autostart:* **System Settings → General → Login Items → Open at Login → `+` → Immich Frame.app**.

### Linux
1. Download **`immich-frame-linux-x86_64.tar.gz`**, extract, and run:
   ```bash
   tar -xzf immich-frame-linux-x86_64.tar.gz
   chmod +x immich-frame
   ./immich-frame
   ```
2. Add your `immich_url` and `immich_api_key` in `~/.config/immich-frame/config.json`.
3. *Optional autostart:* add a `.desktop` launcher in `~/.config/autostart/` or a systemd user unit.

---

### Quick Controls
- **Hover top-right corner**: reveals the hidden `⚙` Quick Settings menu (Weather & Sky, Overhead Flights, Forecast Card, Photo Captions, Favorites Only, Slide Interval, `°C`/`°F`, Sky Preview, and Location)
- `Space` / `→` next photo · `.` cycle weather preview · `W` toggle weather · `F` fullscreen · `Esc` / `Q` quit
