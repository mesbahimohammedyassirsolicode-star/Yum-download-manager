# YDM — Yaasir Download Manager

A fast, resumable download manager in the spirit of IDM, built clean-room from
scratch in pure Python (standard library only — zero dependencies). Ships with
a browser extension for Chrome/Edge/Firefox, HLS video downloading, and a
clipboard monitor that suggests downloads when you copy a file link.

![version](https://img.shields.io/badge/version-0.7-orange) ![python](https://img.shields.io/badge/python-3.10%2B-blue) ![license](https://img.shields.io/badge/license-MIT-green)

## Features

### Download engine
- **Dynamic segmented downloading** — files split across up to 32 parallel
  connections; when a connection finishes, the largest remaining range is
  split in half and redistributed (the IDM trick). Measured **8.4× faster**
  than a single connection on a per-connection-throttled server.
- **Real resume** — pause, close, or lose power; state is saved every second
  and validated with ETag/size on restart.
- **Local web UI** — add links, watch progress/speed/ETA, pause/resume/cancel.
- **Queue + scheduling** — up to 2 concurrent downloads (configurable), each
  can start at a set time. The queue survives restarts.
- **Auto-categorization** — Videos / Music / Documents / Archives / Programs /
  Images / Other, each into its own folder.
- **Speed limit** per download and optional **SHA-256 verification**.
- **Fallback** — single-stream download when a server ignores Range requests.

### Browser extension
- **Automatic capture** — browser downloads are handed to YDM with cookies and
  Referer, so login-gated downloads keep working. If YDM is not running, the
  browser download continues untouched.
- **Ask-first mode** with notification buttons, right-click "Download with
  YDM", and a page-link grabber.
- **Video overlay button** — a "⬇ YDM" button appears over videos with an HLS
  quality menu (360p/720p/1080p…).
- **Stream detection** — `.m3u8`/`.mpd` requests are tracked per tab, even
  when the player uses blob/MSE (hls.js/Shaka).
- Settings: file-type filter, minimum size, excluded domains.

### HLS video downloading
- Quality selection, parallel segment downloads with **resume** (finished
  segments are never re-fetched), **AES-128 decryption** (key rotation, IV
  from playlist or media sequence), fMP4 (`EXT-X-MAP`) and byte-range
  segments, separate audio renditions muxed in.
- Output is **MP4** when ffmpeg is installed, otherwise a playable `.ts`.
- Live streams download the currently available snapshot. DRM-protected
  streams (Widevine/SAMPLE-AES/FairPlay) are refused — YDM never circumvents
  DRM.

### Clipboard monitor
- Copy a file link (zip/exe/mp4/pdf… or `.m3u8`) and YDM suggests the
  download: a notification with buttons, a popup card, and a web-UI banner.
- Plain page URLs are ignored; dismissed links are never suggested again
  (only their SHA-256 hash is kept).
- **Privacy:** clipboard text is never stored or sent anywhere — only
  downloadable URLs are extracted. Turn it off in the UI or with
  `--no-clipboard`.

## Quick start (Windows installer — no Python)

1. Run `YDM-Setup.exe` — per-user install (no admin), Desktop + Start Menu
   shortcuts, clean uninstaller. Downloads go to `Downloads\YDM`.
2. At the end, YDM starts and your browser opens the **setup page**: pick
   Chrome, Edge, Brave, Opera or Firefox, and YDM opens that browser's
   extensions page plus the extension folder — three guided clicks
   (Developer mode → Load unpacked → select folder) and the page confirms
   "Extension connected ✓" by itself.
   Browsers do not allow silent extension installs, so these clicks are the
   official route for a local extension; a Chrome Web Store listing is planned.
3. The exe is unsigned, so SmartScreen may warn once: "More info" → "Run anyway".

A portable `YDM.exe` (no install) is also provided. The repo's GitHub
Actions workflow builds the same app with PyInstaller on a Windows runner
and publishes it as a Release.

## Quick start (Python)

1. Install Python from python.org (tick "Add python.exe to PATH").
2. Download or clone this repo.
3. Start the server: `python ydm.py serve` → open http://127.0.0.1:8765
4. Install the extension: `chrome://extensions` → Developer mode →
   **Load unpacked** → select the `extension` folder.
   (If the icon PNGs are missing, run `python extension/make_icons.py` first.)
5. Or use the CLI:
   - `python ydm.py download "https://example.com/file.zip" -n 8`
   - Resume: run the same command again with the same `-o`.
   - `--limit 500` (KB/s) · `--sha256 <hash>` · `--referer` / `--cookie` for gated links
   - HLS: `python ydm.py download "https://example.com/master.m3u8" --quality 720`

### Build a standalone .exe (optional, on your machine)

```
pip install pyinstaller
pyinstaller --onefile --name YDM ydm.py
```

Run `dist\YDM.exe serve`.

## Tests

```
python tests/test_engine.py
python tests/test_hls.py
python tests/test_clipboard.py
python tests/test_extension_integration.py
node tests/test_logic.js
node tests/test_background.js
node tests/e2e_chromium.js   # needs playwright-core + Chromium + ffmpeg
```

Verified highlights:

- Segmented download checksum-exact; resume after a 50% pause fetched only
  3.25 MB of 6 MB; 8 connections **8.4×** faster than 1 on a throttled server.
- Real-world download: Python 3.12.8 installer (25.8 MB), MD5 matched
  python.org's published value.
- HLS: AES-128 against the NIST SP 800-38A vector and openssl;
  ffmpeg-generated streams (two qualities, AES-128-encrypted, fMP4, separate
  audio) all decode cleanly; resume re-fetched **0** finished segments.
- Clipboard: extraction/classification, dismiss-hash memory, full
  suggest → accept → download flow, and a real X11 clipboard test.
- End-to-end in real Chromium: gated download capture, video overlay quality
  click → 360p MP4, clipboard suggestions accepted from popup and web UI.

## Project layout

- `engine.py` — segmented download engine (splitting, resume, rate limit, checksums, Referer/Cookie)
- `hls.py` — HLS engine (playlists, variants, segments, AES-128, merge/remux)
- `clipboard.py` — clipboard monitor and download suggestions
- `ydm.py` — CLI + web UI server + queue/scheduler/categories + extension API
- `extension/` — browser extension (Chrome/Edge + Firefox) with video overlay
- `tests/` — engine, HLS, clipboard, extension-logic, integration, and Chromium E2E tests

## Roadmap

1. DASH (`.mpd`) downloading behind the same video button
2. Advanced site grabber and batch downloads from a link file
3. Native desktop build (Tauri) — the standalone Windows .exe shipped in v0.6

## License

MIT — see [LICENSE](LICENSE). YDM is an original clean-room implementation;
it contains no code from IDM/Tonec and does not bypass any licensing or DRM.
