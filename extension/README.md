# YDM Browser Extension

Hands browser downloads and videos over to your local YDM server — fast
segmented downloads with resume, in the spirit of IDM.

## What it does
- **Automatic capture:** a browser download pauses, is sent to YDM, and is
  cancelled in the browser only after YDM accepts it. If YDM is not running,
  the download continues in the browser — nothing is lost.
- **Ask-first mode:** a notification with "Download with YDM" / "Keep in
  browser" buttons (no answer within 45 s keeps the browser download).
- **Right-click menus:** "Download with YDM" on links, "Download this media
  with YDM" on images/video/audio, "Download all page links with YDM".
- **Page links (popup):** collects downloadable links and videos on the page;
  pick what you want and send them in one batch.
- **Video overlay button:** a "⬇ YDM" button appears over videos; clicking it
  opens an HLS quality menu or downloads the media file directly.
- **Stream detection:** `.m3u8`/`.mpd` network requests are tracked per tab
  (persisted across service-worker restarts) and listed in the popup.
- **Clipboard suggestions:** when the YDM server spots a copied file link, the
  extension notifies you with Download/Dismiss buttons. The extension itself
  never reads your clipboard.
- **Cookies + Referer:** sent to your local YDM server only, so login-gated
  downloads work. Cookies are never written to disk by YDM.
- **Popup:** server status, capture toggle, mode, connections, live downloads
  with pause/resume, clipboard suggestions, page streams.
- **Settings:** server address, minimum capture size, file-type filter,
  excluded domains (e.g. your bank), overlay and notification toggles.
- Badge with the active-download count and a notification when a download
  finishes.

## Install
Start YDM first: `python ydm.py serve` (keep it running).

**Chrome / Edge / Brave:**
1. Open `chrome://extensions` (Edge: `edge://extensions`).
2. Enable **Developer mode**.
3. **Load unpacked** and select this `extension` folder.
   If the icon PNGs are missing, run `python make_icons.py` first.

**Firefox:**
1. Open `about:debugging#/runtime/this-firefox`.
2. **Load Temporary Add-on** and pick `extension/manifest.firefox.json`.
   - Temporary installs disappear when Firefox closes; a permanent install
     needs Mozilla (AMO) signing.
   - Ask-first mode relies on notification buttons; in Firefox keep the mode
     **Automatic**.

## Permissions (why)
- `downloads`: capture and pause browser downloads.
- `cookies` + `<all_urls>`: read the download URL's cookies and send them to
  your local YDM server only; read page links on request.
- `webRequest`: observe `.m3u8`/`.mpd` requests to detect video streams
  (observation only, no modification).
- `contextMenus`, `notifications`, `storage`, `scripting`, `tabs`, `alarms`:
  menus, notifications, settings, link collection, and the badge.
- Nothing leaves your machine: the only connection is `127.0.0.1:8765`
  (your YDM server).

## Known limits
- `blob:` downloads and downloads that need a form POST stay in the browser
  (they cannot be re-requested).
- HLS is fully supported (qualities, AES-128, fMP4, resume). DASH (`.mpd`)
  is detected but downloading is not supported yet.
- DRM streams (Widevine/SAMPLE-AES/FairPlay) are refused — YDM never
  circumvents DRM.
- Live streams download the currently available snapshot, not a continuous
  recording.
- MP4 output needs ffmpeg installed; without it you get a playable `.ts`.
- If you change the server port, change it in the extension settings too.
