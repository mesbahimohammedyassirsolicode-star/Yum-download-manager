"""YDM — Yaasir Download Manager v0.7

CLI + local web UI on top of engine.py. Standard library only.

Usage:
  python ydm.py download <url> [-o file] [-n 8] [--limit 500] [--sha256 HEX]
  python ydm.py serve [--port 8765] [--dir downloads]
  python ydm.py            (no arguments: serve + open the web UI — exe double-click)
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from engine import Download, DownloadError, human, suggest_filename
from hls import HLSDownload, hls_info, is_hls_url
from clipboard import ClipboardMonitor, SuggestionStore

VERSION = "0.9"


def app_base_dir() -> str:
    """Folder YDM treats as home: next to the .exe when frozen, else the CWD."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.getcwd()


# --------------------------------------------------------------------------
# First-run setup: pick a browser, install the extension with guidance.
# Chrome/Edge/Firefox do not let apps install extensions silently, so YDM
# opens the right page + folder and walks the user through the official
# "Load unpacked" clicks, then detects the extension's first ping.
# --------------------------------------------------------------------------

BROWSERS = [
    {"id": "chrome", "name": "Google Chrome", "page": "chrome://extensions",
     "exe_names": ["chrome", "google-chrome", "google-chrome-stable"],
     "win_paths": [r"Google\Chrome\Application\chrome.exe"],
     "steps": ["Turn on Developer mode (toggle at the top-right)",
               "Click Load unpacked",
               "Select the extension folder (opened for you, path copied to your clipboard)",
               "Done — the YDM icon appears in the toolbar"]},
    {"id": "edge", "name": "Microsoft Edge", "page": "edge://extensions",
     "exe_names": ["microsoft-edge", "msedge"],
     "win_paths": [r"Microsoft\Edge\Application\msedge.exe"],
     "steps": ["Turn on Developer mode (toggle at the bottom-left)",
               "Click Load unpacked",
               "Select the extension folder (opened for you, path copied to your clipboard)",
               "Done — the YDM icon appears in the toolbar"]},
    {"id": "brave", "name": "Brave", "page": "brave://extensions",
     "exe_names": ["brave", "brave-browser"],
     "win_paths": [r"BraveSoftware\Brave-Browser\Application\brave.exe"],
     "steps": ["Turn on Developer mode (toggle at the top-right)",
               "Click Load unpacked",
               "Select the extension folder (opened for you, path copied to your clipboard)",
               "Done — the YDM icon appears in the toolbar"]},
    {"id": "opera", "name": "Opera", "page": "opera://extensions",
     "exe_names": ["opera"],
     "win_paths": [r"Opera\opera.exe", r"Opera GX\opera.exe"],
     "steps": ["Turn on Developer mode (toggle at the top-right)",
               "Click Load unpacked",
               "Select the extension folder (opened for you, path copied to your clipboard)",
               "Done — the YDM icon appears in the toolbar"]},
    {"id": "firefox", "name": "Mozilla Firefox", "page": "about:debugging#/runtime/this-firefox",
     "exe_names": ["firefox"],
     "win_paths": [r"Mozilla Firefox\firefox.exe"],
     "steps": ["Click Load Temporary Add-on…",
               "Select manifest.firefox.json inside the extension folder (opened for you)",
               "Note: Firefox removes temporary add-ons when it closes; keep the capture mode Automatic"]},
]


def extension_dir() -> str:
    here = os.path.dirname(os.path.abspath(__file__))
    for cand in (os.path.join(here, "extension"), os.path.join(app_base_dir(), "extension")):
        if os.path.isfile(os.path.join(cand, "manifest.json")):
            return cand
    return os.path.join(here, "extension")


def _win_browser_exes() -> dict:
    found = {}
    try:
        import winreg
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                key = winreg.OpenKey(hive, r"SOFTWARE\Clients\StartMenuInternet")
            except OSError:
                continue
            i = 0
            while True:
                try:
                    name = winreg.EnumKey(key, i)
                    i += 1
                except OSError:
                    break
                try:
                    cmd = winreg.OpenKey(key, name + r"\shell\open\command")
                    val, _ = winreg.QueryValueEx(cmd, "")
                    exe = val.strip().strip('"').split('"')[0]
                    found[name.lower()] = exe
                except OSError:
                    pass
    except ImportError:
        pass
    return found


def detect_browsers() -> list:
    out = []
    win_exes = _win_browser_exes() if sys.platform.startswith("win") else {}
    roots = [os.environ.get("ProgramFiles", ""), os.environ.get("ProgramFiles(x86)", ""),
             os.environ.get("LOCALAPPDATA", "")]
    for b in BROWSERS:
        exe = ""
        for name in b["exe_names"]:
            exe = shutil.which(name) or ""
            if exe:
                break
        if not exe and sys.platform.startswith("win"):
            for reg_name, reg_exe in win_exes.items():
                if b["id"] in reg_name.replace(" ", "") and os.path.isfile(reg_exe):
                    exe = reg_exe
                    break
        if not exe and sys.platform.startswith("win"):
            for root in roots:
                if not root:
                    continue
                for rel in b["win_paths"]:
                    cand = os.path.join(root, rel)
                    if os.path.isfile(cand):
                        exe = cand
                        break
                if exe:
                    break
        icons = {"chrome": "🌐", "edge": "🌊", "brave": "🦁", "opera": "🔴", "firefox": "🦊"}
        out.append({"id": b["id"], "name": b["name"], "page": b["page"],
                    "icon": icons.get(b["id"], "🌐"),
                    "installed": bool(exe), "exe": exe, "steps": b["steps"]})
    return out


def _launch(cmd) -> bool:
    if os.environ.get("YDM_SETUP_NO_LAUNCH"):
        return False
    try:
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except Exception:
        return False


def open_folder(path: str) -> bool:
    if sys.platform.startswith("win"):
        return _launch(["explorer.exe", f"/select,{path}"])
    if sys.platform == "darwin":
        return _launch(["open", path])
    return _launch(["xdg-open", path])


def copy_to_clipboard(text: str) -> bool:
    if not sys.platform.startswith("win") or os.environ.get("YDM_SETUP_NO_LAUNCH"):
        return False
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        data = text.encode("utf-16-le") + b"\x00\x00"
        handle = kernel32.GlobalAlloc(0x0002, len(data))  # GMEM_MOVEABLE
        ptr = kernel32.GlobalLock(handle)
        ctypes.memmove(ptr, data, len(data))
        kernel32.GlobalUnlock(handle)
        if not user32.OpenClipboard(None):
            return False
        user32.EmptyClipboard()
        ok = bool(user32.SetClipboardData(13, handle))  # CF_UNICODETEXT
        user32.CloseClipboard()
        return ok
    except Exception:
        return False

CATEGORIES = {
    "Videos": {".mp4", ".mkv", ".avi", ".mov", ".webm", ".wmv", ".flv", ".m4v"},
    "Music": {".mp3", ".flac", ".wav", ".ogg", ".m4a", ".aac"},
    "Documents": {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".txt", ".md", ".csv"},
    "Archives": {".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".iso"},
    "Programs": {".exe", ".msi", ".apk", ".dmg", ".deb", ".rpm"},
    "Images": {".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".bmp"},
}


def category_for(filename: str) -> str:
    ext = os.path.splitext(filename)[1].lower()
    for cat, exts in CATEGORIES.items():
        if ext in exts:
            return cat
    return "Other"


def unique_path(path: str) -> str:
    if not os.path.exists(path) and not os.path.exists(path + ".part"):
        return path
    if os.path.exists(path + ".part"):
        return path  # resume target
    base, ext = os.path.splitext(path)
    i = 1
    while os.path.exists(f"{base} ({i}){ext}"):
        i += 1
    return f"{base} ({i}){ext}"


# ---------------------------------------------------------------- CLI
def cli_download(args) -> int:
    dest = args.output
    if not dest:
        dest = suggest_filename(args.url)
    if is_hls_url(args.url):
        if dest.lower().endswith(".m3u8"):
            dest = dest[:-5] + ".mp4"
        d = HLSDownload(args.url, dest, connections=args.connections,
                        limit_bps=args.limit * 1024, quality=args.quality,
                        referer=args.referer or None, cookie=args.cookie or None)
        last = {"t": 0.0}

        def show_hls(dl):
            now = time.time()
            if now - last["t"] < 0.5 and dl.status == "downloading":
                return
            last["t"] = now
            pct = dl.progress * 100
            bar = "#" * int(pct // 2) + "-" * (50 - int(pct // 2))
            sys.stdout.write(f"\r[{bar}] {pct:5.1f}%  {human(dl.downloaded)}  {human(dl.speed_bps)}/s   ")
            sys.stdout.flush()

        d.on_progress = show_hls
        try:
            status = d.start()
        except KeyboardInterrupt:
            d.pause()
            time.sleep(0.5)
            print(f"\nPaused. Resume with:  python ydm.py download \"{args.url}\" -o \"{dest}\"")
            return 130
        except DownloadError as exc:
            print(f"\nError: {exc}")
            return 1
        print(f"\n{status}: {d.dest} ({human(os.path.getsize(d.dest)) if os.path.exists(d.dest) else '?'})")
        return 0 if status == "done" else 1
    d = Download(args.url, dest, connections=args.connections,
                 limit_bps=args.limit * 1024, sha256=args.sha256,
                 referer=args.referer or None, cookie=args.cookie or None)
    last = {"t": 0.0}

    def show(dl: Download):
        now = time.time()
        if now - last["t"] < 0.5 and dl.status == "downloading":
            return
        last["t"] = now
        if dl.size:
            pct = dl.progress * 100
            bar = "#" * int(pct // 2) + "-" * (50 - int(pct // 2))
            eta = ""
            if dl.speed_bps > 0:
                eta = f" ETA {int((dl.size - dl.downloaded) / dl.speed_bps)}s"
            sys.stdout.write(
                f"\r[{bar}] {pct:5.1f}%  {human(dl.downloaded)}/{human(dl.size)}"
                f"  {human(dl.speed_bps)}/s{eta}   ")
        else:
            sys.stdout.write(f"\r{human(dl.downloaded)}  {human(dl.speed_bps)}/s   ")
        sys.stdout.flush()

    d.on_progress = show
    try:
        status = d.start()
    except KeyboardInterrupt:
        d.pause()
        time.sleep(0.5)
        print(f"\nPaused. Resume with:  python ydm.py download \"{args.url}\" -o \"{dest}\"")
        return 130
    except DownloadError as exc:
        print(f"\nError: {exc}")
        return 1
    print(f"\n{status}: {dest} ({human(os.path.getsize(dest)) if os.path.exists(dest) else '?'})")
    return 0 if status == "done" else 1


# ---------------------------------------------------------------- Manager
class Manager:
    def __init__(self, base_dir: str, max_concurrent: int = 2):
        self.base_dir = os.path.abspath(base_dir)
        self.max_concurrent = max_concurrent
        self.items: dict[str, dict] = {}
        self._lock = threading.Lock()
        self._seq = 0
        os.makedirs(self.base_dir, exist_ok=True)
        self._load()
        threading.Thread(target=self._scheduler_loop, daemon=True).start()

    # persistence (queue survives restarts; engine state handles byte-level resume)
    def _queue_path(self) -> str:
        return os.path.join(self.base_dir, ".ydm-queue.json")

    def _save(self) -> None:
        with self._lock:
            # cookies stay in memory only, never on disk
            data = [{k: v for k, v in it.items() if k not in ("dl", "cookie")}
                    for it in self.items.values()]
        tmp = self._queue_path() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        os.replace(tmp, self._queue_path())

    def _load(self) -> None:
        if not os.path.exists(self._queue_path()):
            return
        try:
            with open(self._queue_path(), encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:
            return
        for it in data:
            it["dl"] = None
            if it.get("status") in ("downloading", "queued"):
                it["status"] = "paused"
            self.items[it["id"]] = it
            try:
                self._seq = max(self._seq, int(it["id"]))
            except Exception:
                pass

    def add(self, url: str, connections: int = 8, limit_kbps: float = 0,
            start_at: str = "", filename: str = "", referer: str = "",
            cookie: str = "", quality="best") -> dict:
        name = filename.strip() or suggest_filename(url)
        if "." not in name:  # GUID/temp names from browsers: prefer the URL's real name
            url_name = suggest_filename(url)
            if "." in url_name:
                name = url_name
        kind = "hls" if (is_hls_url(url) or name.lower().endswith(".m3u8")) else "file"
        if kind == "hls":
            base = name[:-5] if name.lower().endswith(".m3u8") else os.path.splitext(name)[0]
            name = (base or "video") + ".mp4"
            cat = "Videos"
        else:
            cat = category_for(name)
        dest = unique_path(os.path.join(self.base_dir, cat, name))
        with self._lock:
            self._seq += 1
            item_id = str(self._seq)
            item = {
                "id": item_id, "url": url, "filename": os.path.basename(dest),
                "category": cat, "dest": dest, "connections": connections,
                "limit_kbps": limit_kbps, "start_at": start_at,
                "referer": referer, "cookie": cookie,
                "kind": kind, "quality": quality,
                "status": "queued", "error": "", "added": time.time(), "dl": None,
            }
            self.items[item_id] = item
        self._save()
        return self._public(item)

    def _public(self, item: dict) -> dict:
        dl: Download | None = item.get("dl")
        out = {k: v for k, v in item.items() if k not in ("dl", "cookie")}
        if dl is not None:
            out.update({
                "status": dl.status if dl.status != "idle" else item["status"],
                "size": dl.size or 0, "downloaded": dl.downloaded,
                "progress": round(dl.progress, 4), "speed_bps": round(dl.speed_bps),
                "segments": len(dl.segments), "error": dl.error or item.get("error", ""),
            })
            if item.get("kind") == "hls":
                variant = getattr(dl, "variant", None) or {}
                out.update({"variant_height": variant.get("height"),
                            "variant_bandwidth": variant.get("bandwidth"),
                            "is_live": bool(getattr(dl, "is_live", False)),
                            "duration": getattr(dl, "total_duration", 0)})
        else:
            part = item["dest"] + ".part"
            state = item["dest"] + ".ydm.json"
            downloaded, size = 0, 0
            if os.path.exists(state):
                try:
                    with open(state, encoding="utf-8") as fh:
                        st = json.load(fh)
                    size = st.get("size") or 0
                    downloaded = sum(s.get("done", 0) for s in st.get("segments", []))
                except Exception:
                    pass
            elif os.path.exists(item["dest"]):
                size = downloaded = os.path.getsize(item["dest"])
                if item["status"] != "done":
                    out["status"] = "done"
            out.update({"size": size, "downloaded": downloaded,
                        "progress": round(downloaded / size, 4) if size else 0,
                        "speed_bps": 0, "segments": 0})
        return out

    def known_urls(self) -> set[str]:
        with self._lock:
            return {it["url"] for it in self.items.values()}

    def list_items(self) -> list[dict]:
        with self._lock:
            items = sorted(self.items.values(), key=lambda i: i["added"], reverse=True)
        return [self._public(i) for i in items]

    # -- settings (persisted) ------------------------------------------------
    def _settings_path(self) -> str:
        return os.path.join(self.base_dir, ".ydm-settings.json")

    def load_settings(self) -> dict:
        s = {"concurrent": self.max_concurrent, "connections": 8, "limit_kbps": 0}
        try:
            with open(self._settings_path(), encoding="utf-8") as fh:
                s.update(json.load(fh))
        except Exception:
            pass
        self.max_concurrent = max(1, min(8, int(s["concurrent"])))
        s["concurrent"] = self.max_concurrent
        return s

    def save_settings(self, patch: dict) -> dict:
        s = self.load_settings()
        for k in ("concurrent", "connections", "limit_kbps"):
            if k in patch and patch[k] is not None:
                s[k] = patch[k]
        s["concurrent"] = max(1, min(8, int(s["concurrent"])))
        s["connections"] = max(1, min(32, int(s["connections"])))
        s["limit_kbps"] = max(0, float(s["limit_kbps"]))
        self.max_concurrent = s["concurrent"]
        try:
            tmp = self._settings_path() + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(s, fh)
            os.replace(tmp, self._settings_path())
        except OSError:
            pass
        return s

    def stats(self) -> dict:
        items = self.list_items()
        return {
            "active": sum(1 for i in items if i["status"] == "downloading"),
            "queued": sum(1 for i in items if i["status"] == "queued"),
            "done": sum(1 for i in items if i["status"] == "done"),
            "total_speed_bps": sum(i.get("speed_bps") or 0 for i in items),
            "total_downloaded": sum(i.get("downloaded") or 0 for i in items),
            "total": len(items),
        }

    def pause_all(self) -> int:
        n = 0
        for item in list(self.items.values()):
            if item["status"] in ("downloading", "queued") and self.pause(item["id"]):
                n += 1
        return n

    def resume_all(self) -> int:
        n = 0
        for item in list(self.items.values()):
            if item["status"] in ("paused", "error", "cancelled") and self.resume(item["id"]):
                n += 1
        return n

    def clear_done(self) -> int:
        n = 0
        for item in list(self.items.values()):
            if item["status"] in ("done", "cancelled"):
                if self.remove(item["id"]):
                    n += 1
        return n

    def _running_count(self) -> int:
        return sum(1 for i in self.items.values()
                   if i.get("dl") is not None and i["dl"].status == "downloading")

    def _due(self, item: dict) -> bool:
        start_at = (item.get("start_at") or "").strip()
        if not start_at:
            return True
        try:
            hh, mm = (int(x) for x in start_at.split(":"))
        except Exception:
            return True
        now = datetime.now()
        due = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if due > now and (due - now) > timedelta(hours=12):
            due -= timedelta(days=1)
        return now >= due

    def _scheduler_loop(self) -> None:
        while True:
            time.sleep(1.0)
            with self._lock:
                candidates = [i for i in self.items.values() if i["status"] == "queued"]
            for item in candidates:
                if self._running_count() >= self.max_concurrent:
                    break
                if self._due(item):
                    self._start(item)

    def _start(self, item: dict) -> None:
        if item.get("kind") == "hls":
            dl = HLSDownload(item["url"], item["dest"], connections=item["connections"],
                             limit_bps=item["limit_kbps"] * 1024,
                             quality=item.get("quality", "best"),
                             referer=item.get("referer") or None,
                             cookie=item.get("cookie") or None)
        else:
            dl = Download(item["url"], item["dest"], connections=item["connections"],
                          limit_bps=item["limit_kbps"] * 1024,
                          referer=item.get("referer") or None,
                          cookie=item.get("cookie") or None)
        item["dl"] = dl
        item["status"] = "downloading"
        item["error"] = ""
        self._save()

        def run():
            try:
                dl.start()
            except Exception:
                pass
            item["status"] = dl.status
            item["error"] = dl.error or ""
            if getattr(dl, "dest", None):
                item["dest"] = dl.dest
                item["filename"] = os.path.basename(dl.dest)
            self._save()

        threading.Thread(target=run, daemon=True).start()

    def pause(self, item_id: str) -> bool:
        item = self.items.get(item_id)
        if not item:
            return False
        if item.get("dl"):
            item["dl"].pause()
        item["status"] = "paused"
        self._save()
        return True

    def resume(self, item_id: str) -> bool:
        item = self.items.get(item_id)
        if not item:
            return False
        item["status"] = "queued"
        item["start_at"] = ""
        self._save()
        return True

    def cancel(self, item_id: str) -> bool:
        item = self.items.get(item_id)
        if not item:
            return False
        if item.get("dl"):
            item["dl"].cancel()
        item["status"] = "cancelled"
        self._save()
        return True

    def remove(self, item_id: str, delete_files: bool = False) -> bool:
        item = self.items.pop(item_id, None)
        if not item:
            return False
        if item.get("dl"):
            item["dl"].cancel()
        if delete_files:
            for p in (item["dest"], item["dest"] + ".part", item["dest"] + ".ydm.json"):
                if os.path.exists(p):
                    os.remove(p)
        self._save()
        return True


# ---------------------------------------------------------------- Web UI
PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>YDM_ Command Center</title>
<meta name="description" content="YDM — your download manager: fast segmented downloads with resume, browser extension and HLS video downloading">
<link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'><rect width='100' height='100' rx='20' fill='%23050807'/><text x='50' y='72' font-size='62' text-anchor='middle' fill='%2339ff88' font-family='monospace' font-weight='bold'>Y</text></svg>">
<style>
:root{--bg:#050807;--panel:#070d08;--panel2:#081009;--line:#1d5c33;--line2:#12351f;--txt:#c9f5d6;--mut:#5f8a6c;--dim:#41634c;--grn:#39ff88;--amb:#ffb02e;--red:#ff5c5c}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--txt);font-family:"JetBrains Mono",ui-monospace,Consolas,"Courier New",monospace;padding:18px 22px;font-size:14px}
.wrap{max-width:1240px;margin:0 auto}
.top{display:flex;justify-content:space-between;align-items:center;gap:12px;border:1px solid var(--line2);background:var(--panel2);padding:12px 16px;flex-wrap:wrap}
.logo{font-size:19px;font-weight:900;color:var(--grn);letter-spacing:.02em}
.logo span{color:#f0883e}
.top .r{font-size:12px;color:var(--mut);display:flex;gap:14px;align-items:center;flex-wrap:wrap}
.top .r b{color:var(--grn)}
.top .r .amb{color:var(--amb)}
.tbtn{background:transparent;border:1px solid var(--line);color:var(--txt);padding:6px 12px;font-family:inherit;font-size:12px;cursor:pointer;text-decoration:none}
.tbtn:hover{background:#0d2013}
.graph{margin-top:12px;border:1px solid var(--line2);background:var(--panel);padding:14px 16px}
.graph .h{display:flex;justify-content:space-between;font-size:12px;color:var(--mut);flex-wrap:wrap;gap:8px}
.graph .h b{color:var(--grn)}
.big{font-size:32px;color:var(--grn);font-weight:900;min-width:210px}
.gflex{display:flex;align-items:flex-end;gap:18px}
canvas#tp{flex:1;height:84px;width:100%}
#sugg{margin-top:12px;display:none}
.suggrow{border:1px solid var(--amb);background:#140f04;padding:11px 14px;display:flex;gap:12px;align-items:center;margin-bottom:8px;flex-wrap:wrap}
.suggrow .u{color:var(--amb);word-break:break-all;flex:1;font-size:13px}
.cmd{margin-top:12px;border:1px solid var(--line);background:var(--panel2);padding:12px 14px}
.cmdline{display:flex;gap:8px;align-items:center}
.pre{color:var(--grn);font-weight:900}
#url{flex:1;background:#04120a;border:1px solid var(--line2);color:#eafff1;padding:11px 12px;font-family:inherit;font-size:14px;min-width:180px}
.run{background:var(--grn);color:#04120a;border:0;padding:11px 26px;font-weight:900;font-family:inherit;cursor:pointer;font-size:14px}
.run:hover{background:#5cff9d}
.opts{display:flex;gap:14px;flex-wrap:wrap;margin-top:12px;align-items:center;font-size:12.5px;color:var(--mut)}
.opts select,.opts input{background:#04120a;border:1px solid var(--line2);color:var(--txt);padding:6px 8px;font-family:inherit;font-size:12.5px}
#search{margin-left:auto;min-width:180px}
.filters{display:flex;gap:8px;margin:14px 0 4px;flex-wrap:wrap;align-items:center}
.fbtn{background:transparent;border:1px solid var(--line);color:var(--txt);padding:6px 12px;font-family:inherit;font-size:12.5px;cursor:pointer}
.fbtn.on{background:var(--grn);color:#04120a;font-weight:900}
.bulk{margin-left:auto;display:flex;gap:14px;font-size:12.5px}
.bulk button{background:none;border:0;color:var(--amb);font-family:inherit;cursor:pointer;font-size:12.5px;padding:0}
.bulk button:hover{text-decoration:underline}
table{width:100%;border-collapse:collapse;margin-top:10px;font-size:13px}
th{text-align:left;color:var(--mut);border-bottom:1px solid var(--line);padding:8px 10px;font-size:11.5px;letter-spacing:.06em}
td{padding:11px 10px;border-bottom:1px solid #0e2415;vertical-align:middle}
tr:hover td{background:#0a140c}
.fname{color:#eafff1;font-weight:700;word-break:break-all}
.fmeta{color:var(--dim);font-size:11.5px;margin-top:2px}
.badge{display:inline-block;border:1px solid var(--line);color:var(--grn);font-size:10.5px;padding:1px 6px;margin-left:7px;vertical-align:middle}
.badge.live{border-color:var(--red);color:var(--red)}
.st{font-size:11px;font-weight:900;letter-spacing:.04em}
.st.downloading{color:var(--amb)}.st.done{color:var(--grn)}.st.paused,.st.queued{color:var(--mut)}.st.error{color:var(--red)}.st.cancelled{color:var(--dim)}
.bar{height:8px;background:#0c1a0f;border:1px solid var(--line);width:210px;max-width:32vw}
.bar i{display:block;height:100%;background:repeating-linear-gradient(90deg,var(--grn) 0 8px,#1d5c33 8px 10px)}
.pct{font-size:12px;color:var(--mut);margin-top:3px}
.seg{color:var(--grn);letter-spacing:1px;font-size:12px;white-space:nowrap}
.seg .off{color:#1d5c33}
.act{background:transparent;border:0;color:var(--txt);font-family:inherit;font-size:12.5px;cursor:pointer;padding:2px 4px}
.act:hover{color:var(--grn)}
.act.x{color:var(--red)}
.err{color:var(--red);font-size:11.5px}
.foot{margin-top:14px;display:flex;gap:18px;font-size:12px;color:var(--mut);flex-wrap:wrap}
.foot b{color:var(--grn)}
.keys{margin-top:10px;font-size:11.5px;color:var(--dim)}
kbd{border:1px solid var(--line);padding:1px 5px;color:var(--txt)}
#settings{display:none;margin-top:12px;border:1px solid var(--line2);background:var(--panel);padding:14px 16px}
#settings .row{display:flex;gap:16px;flex-wrap:wrap;align-items:center;font-size:12.5px;color:var(--mut)}
#settings select,#settings input{background:#04120a;border:1px solid var(--line2);color:var(--txt);padding:6px 8px;font-family:inherit}
#toasts{position:fixed;right:18px;bottom:18px;display:flex;flex-direction:column;gap:8px;z-index:50}
.toast{background:var(--panel2);border:1px solid var(--grn);color:var(--txt);padding:10px 14px;font-size:13px;box-shadow:0 8px 24px rgba(0,0,0,.5)}
.empty{border:1px dashed var(--line);padding:34px;text-align:center;color:var(--mut);margin-top:12px}
@media(max-width:760px){.big{font-size:24px;min-width:130px}th:nth-child(4),td:nth-child(4){display:none}.bar{width:120px}}
</style>
</head>
<body>
<div class="wrap">
<div class="top">
  <div class="logo">YDM<span>_</span> COMMAND CENTER</div>
  <div class="r">
    <span>SRV: <b id="srv">127.0.0.1:8765</b></span>
    <span>EXT: <b id="extState">[CHECKING]</b></span>
    <span>CLIPBOARD: <b class="amb" id="clipState">[WATCHING]</b></span>
    <a class="tbtn" href="/setup">[EXT SETUP]</a>
    <button class="tbtn" id="settingsBtn">[SETTINGS]</button>
  </div>
</div>

<div class="graph">
  <div class="h"><span>THROUGHPUT (60S)</span><span>ACTIVE: <b id="stActive">0</b> &nbsp; DOWNLOADED: <b id="stDown">0 B</b> &nbsp; DONE: <b id="stDone">0</b> &nbsp; PEAK: <b id="stPeak">0 B/s</b></span></div>
  <div class="gflex"><div class="big" id="bigSpeed">0 B/s</div><canvas id="tp" width="900" height="84"></canvas></div>
</div>

<div id="sugg"></div>

<div class="cmd">
  <div class="cmdline"><span class="pre">ydm&gt;</span><input id="url" placeholder="add https://example.com/file.zip"><button class="tbtn" id="pasteBtn">[PASTE]</button><button class="run" id="addBtn">RUN</button></div>
  <div class="opts">
    <label>--conns <select id="conns"></select></label>
    <label>--limit-kbps <input id="limit" type="number" min="0" value="0" style="width:80px"></label>
    <label>--start-at <input id="startat" type="time"></label>
    <label>--hls <select id="quality"><option value="best">best</option><option value="1080">1080p</option><option value="720">720p</option><option value="480">480p</option><option value="360">360p</option><option value="worst">worst</option></select></label>
    <input id="search" placeholder="/search...">
  </div>
</div>

<div id="settings">
  <div class="row">
    <label>--concurrent <select id="setConcurrent"></select></label>
    <label>--default-conns <select id="setConns"></select></label>
    <label>--default-limit-kbps <input id="setLimit" type="number" min="0" style="width:90px"></label>
    <label>CLIPBOARD <button class="tbtn" id="clipToggle">[ON]</button></label>
    <button class="run" id="saveSettings" style="padding:8px 18px">SAVE</button>
    <span id="dirLabel" style="color:var(--dim)"></span>
  </div>
</div>

<div class="filters">
  <button class="fbtn on" data-f="all">[ALL]</button>
  <button class="fbtn" data-f="downloading">[DOWNLOADING]</button>
  <button class="fbtn" data-f="paused">[PAUSED]</button>
  <button class="fbtn" data-f="done">[DONE]</button>
  <select id="catFilter" style="background:#04120a;border:1px solid var(--line2);color:var(--txt);padding:6px 8px;font-family:inherit;font-size:12.5px">
    <option value="">ALL CATEGORIES</option><option>Videos</option><option>Music</option><option>Documents</option><option>Archives</option><option>Programs</option><option>Images</option><option>Other</option>
  </select>
  <div class="bulk"><button id="pauseAll">[P]ause all</button><button id="resumeAll">[R]esume all</button><button id="clearDone">[C]lear done</button></div>
</div>

<div id="tableWrap"></div>

<div class="foot"><span>ACTIVE <b id="fActive">0</b></span><span>QUEUED <b id="fQueued">0</b></span><span>DONE <b id="fDone">0</b></span><span>SESSION <b id="fSession">0 B</b></span><span>LIMIT <b id="fLimit">∞</b></span></div>
<div class="keys"><kbd>N</kbd> new &nbsp;<kbd>P</kbd> pause all &nbsp;<kbd>R</kbd> resume all &nbsp;<kbd>C</kbd> clear done &nbsp;<kbd>/</kbd> search</div>
</div>
<div id="toasts"></div>

<script>
const $ = id => document.getElementById(id);
let filter = "all", catFilter = "", query = "", lastItems = [], suggSig = "";
let tpHist = [], peak = 0, clipOn = true, settingsLoaded = false;

function fmtSize(b){ if(!b) return "0 B"; const u=["B","KB","MB","GB","TB"]; let i=0; while(b>=1024&&i<4){b/=1024;i++} return b.toFixed(b>=100?0:1)+" "+u[i]; }
function fmtSpeed(b){ return fmtSize(b)+"/s"; }
function fmtEta(it){ if(it.status!=="downloading"||!it.speed_bps||!it.size) return "--"; const s=(it.size-it.downloaded)/it.speed_bps; if(s<60) return "~"+Math.round(s)+"s"; if(s<3600) return "~"+Math.round(s/60)+"m"; return "~"+(s/3600).toFixed(1)+"h"; }
function esc(s){ return String(s||"").replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;"); }
async function api(path, body){ const r = await fetch(path,{method:body?"POST":"GET",headers:{"Content-Type":"application/json"},body:body?JSON.stringify(body):undefined}); return r.json(); }
function toast(msg){ const t=document.createElement("div"); t.className="toast"; t.textContent="> "+msg; $("toasts").appendChild(t); setTimeout(()=>t.remove(),3200); }

function fillConns(sel, val){ sel.innerHTML=""; [1,2,4,6,8,12,16,24,32].forEach(n=>{ const o=document.createElement("option"); o.value=n; o.textContent=n; if(n===val)o.selected=true; sel.appendChild(o); }); }
fillConns($("conns"), 8); fillConns($("setConns"), 8);
(function(){ const s=$("setConcurrent"); for(let i=1;i<=8;i++){ const o=document.createElement("option"); o.value=i; o.textContent=i; s.appendChild(o);} })();

function segBlocks(it){ const n=Math.min(it.segments||0,16); if(!n) return '<span class="seg"><span class="off">—</span></span>'; const on=Math.round((it.progress||0)*n); let h=""; for(let i=0;i<n;i++) h+='<span class="'+(i<on?"":"off")+'">█</span>'; return '<span class="seg">'+h+" ("+(it.segments||n)+")</span>"; }

function rowHtml(it){
  const pct = Math.round((it.progress||0)*100);
  const st = it.status.toUpperCase();
  let badges = "";
  if(it.kind==="hls"){ badges += '<span class="badge">HLS'+(it.variant_height?":"+it.variant_height+"p":"")+"</span>"; if(it.is_live) badges+='<span class="badge live">LIVE</span>'; }
  const meta = esc(it.category)+" · "+fmtSize(it.downloaded)+(it.size?" / "+fmtSize(it.size):"")+(it.kind==="hls"&&it.duration?" · "+Math.round(it.duration)+"s":"");
  let acts = "";
  if(it.status==="downloading") acts += '<button class="act" data-act="pause" data-id="'+it.id+'">[P]ause</button>';
  if(it.status==="paused"||it.status==="error"||it.status==="cancelled") acts += '<button class="act" data-act="resume" data-id="'+it.id+'">[R]esume</button>';
  if(it.status==="downloading"||it.status==="queued") acts += '<button class="act x" data-act="cancel" data-id="'+it.id+'">[X]</button>';
  if(it.status==="done") acts += '<button class="act" data-act="open" data-id="'+it.id+'">[O]pen</button>';
  acts += '<button class="act x" data-act="remove" data-id="'+it.id+'">[DEL]</button>';
  return "<tr><td><div class='fname'>"+esc(it.filename)+badges+"</div><div class='fmeta'>"+meta+"</div>"+(it.error?"<div class='err'>ERR: "+esc(it.error)+"</div>":"")+"</td>"
    +"<td><span class='st "+it.status+"'>"+st+"</span></td>"
    +"<td><div class='bar'><i style='width:"+pct+"%'></i></div><div class='pct'>"+pct+"%</div></td>"
    +"<td>"+segBlocks(it)+"</td>"
    +"<td>"+(it.status==="downloading"?fmtSpeed(it.speed_bps):"--")+"</td>"
    +"<td>"+(it.is_live&&it.status==="downloading"?"LIVE":fmtEta(it))+"</td>"
    +"<td>"+acts+"</td></tr>";
}

function render(items){
  let list = items.filter(it=>{
    if(filter==="downloading" && it.status!=="downloading") return false;
    if(filter==="paused" && !(it.status==="paused"||it.status==="queued")) return false;
    if(filter==="done" && it.status!=="done") return false;
    if(catFilter && it.category!==catFilter) return false;
    if(query && it.filename.toLowerCase().indexOf(query)<0) return false;
    return true;
  });
  if(!list.length){ $("tableWrap").innerHTML = '<div class="empty">NO DOWNLOADS — paste a link above and hit RUN</div>'; return; }
  $("tableWrap").innerHTML = "<table><tr><th>FILE</th><th>STATUS</th><th>PROGRESS</th><th>SEGMENTS</th><th>SPEED</th><th>ETA</th><th>ACTIONS</th></tr>"+list.map(rowHtml).join("")+"</table>";
  document.querySelectorAll("[data-act]").forEach(b=>b.onclick=async()=>{
    const id=b.dataset.id, act=b.dataset.act;
    if(act==="open"){ await api("/api/open-folder",{id}); toast("folder opened"); return; }
    await api("/api/"+act,{id}); toast(act+" -> #"+id); refresh();
  });
}

function drawTp(){
  const c=$("tp"), ctx=c.getContext("2d"); const W=c.width,H=c.height;
  ctx.clearRect(0,0,W,H);
  if(tpHist.length<2) return;
  const max=Math.max.apply(null,tpHist.concat([1024]));
  ctx.beginPath();
  tpHist.forEach((v,i)=>{ const x=i/(59)*W, y=H-6-(v/max)*(H-16); i?ctx.lineTo(x,y):ctx.moveTo(x,y); });
  ctx.strokeStyle="#39ff88"; ctx.lineWidth=2.5; ctx.stroke();
  ctx.lineTo((tpHist.length-1)/59*W,H); ctx.lineTo(0,H); ctx.closePath();
  ctx.fillStyle="rgba(57,255,136,.10)"; ctx.fill();
}

async function refresh(){
  try{
    const d = await api("/api/list");
    lastItems = d.items||[];
    const st = d.stats||{};
    $("bigSpeed").textContent = fmtSpeed(st.total_speed_bps||0);
    $("stActive").textContent = st.active||0;
    $("stDown").textContent = fmtSize(st.total_downloaded||0);
    $("stDone").textContent = st.done||0;
    $("fActive").textContent = st.active||0;
    $("fQueued").textContent = st.queued||0;
    $("fDone").textContent = st.done||0;
    $("fSession").textContent = fmtSize(st.total_downloaded||0);
    peak = Math.max(peak, st.total_speed_bps||0);
    $("stPeak").textContent = fmtSpeed(peak);
    tpHist.push(st.total_speed_bps||0); if(tpHist.length>60) tpHist.shift();
    drawTp();
    $("srv").textContent = location.host;
    $("dirLabel").textContent = "DIR: "+(d.dir||"");
    if(d.settings && !settingsLoaded){ settingsLoaded=true; $("setConcurrent").value=d.settings.concurrent; fillConns($("setConns"), d.settings.connections); fillConns($("conns"), d.settings.connections); $("setLimit").value=d.settings.limit_kbps; $("limit").value=d.settings.limit_kbps; $("fLimit").textContent = d.settings.limit_kbps? d.settings.limit_kbps+" KB/s" : "∞"; }
    render(lastItems);
  }catch(e){ $("bigSpeed").textContent = "OFFLINE"; }
  try{
    const s = await api("/api/suggestions");
    clipOn = !!(s.clipboard && s.clipboard.enabled);
    $("clipState").textContent = clipOn?"[WATCHING]":"[OFF]";
    $("clipToggle").textContent = clipOn?"[ON]":"[OFF]";
    const items = s.suggestions||[];
    const sig = items.map(i=>i.id).join(",");
    if(sig!==suggSig){
      suggSig=sig;
      const box=$("sugg");
      if(!items.length){ box.style.display="none"; box.innerHTML=""; }
      else{
        box.style.display="block";
        box.innerHTML = items.map(i=>'<div class="suggrow"><span class="u">CLIP&gt; '+esc(i.url)+'</span><button class="run" style="padding:7px 16px" data-sugg="'+i.id+'" data-sact="accept">[DOWNLOAD]</button><button class="tbtn" data-sugg="'+i.id+'" data-sact="dismiss">[DISMISS]</button></div>').join("");
        box.querySelectorAll("[data-sugg]").forEach(b=>b.onclick=async()=>{ await api("/api/suggestions/"+b.dataset.sugg+"/"+b.dataset.sact,{}); toast(b.dataset.sact==="accept"?"download started":"dismissed"); suggSig=""; refresh(); });
      }
    }
  }catch(e){}
  try{ const s2 = await api("/api/setup/status"); $("extState").textContent = s2.ext_seen?"[CONNECTED]":"[NOT SEEN]"; }catch(e){}
}

$("addBtn").onclick = async()=>{
  const url=$("url").value.trim(); if(!url) return;
  const q=$("quality").value;
  await api("/api/add",{url, connections:Number($("conns").value), limit_kbps:Number($("limit").value||0), start_at:$("startat").value, quality:isNaN(Number(q))?q:Number(q)});
  $("url").value=""; toast("queued: "+url.slice(0,60)); refresh();
};
$("url").addEventListener("keydown",e=>{ if(e.key==="Enter") $("addBtn").click(); });
$("pasteBtn").onclick = async()=>{ try{ $("url").value = await navigator.clipboard.readText(); }catch(e){ toast("clipboard blocked - paste manually"); } };
document.querySelectorAll(".fbtn").forEach(b=>b.onclick=()=>{ document.querySelectorAll(".fbtn").forEach(x=>x.classList.remove("on")); b.classList.add("on"); filter=b.dataset.f; render(lastItems); });
$("catFilter").onchange = e=>{ catFilter=e.target.value; render(lastItems); };
$("search").oninput = e=>{ query=e.target.value.toLowerCase(); render(lastItems); };
$("pauseAll").onclick = async()=>{ const r=await api("/api/pause-all",{}); toast("paused "+r.count); refresh(); };
$("resumeAll").onclick = async()=>{ const r=await api("/api/resume-all",{}); toast("resumed "+r.count); refresh(); };
$("clearDone").onclick = async()=>{ const r=await api("/api/clear-done",{}); toast("cleared "+r.count); refresh(); };
$("settingsBtn").onclick = ()=>{ const s=$("settings"); s.style.display = s.style.display==="block"?"none":"block"; };
$("clipToggle").onclick = async()=>{ const r=await api("/api/settings",{clipboard:!clipOn}); clipOn=r.clipboard; toast("clipboard "+(clipOn?"on":"off")); refresh(); };
$("saveSettings").onclick = async()=>{
  const r=await api("/api/settings",{concurrent:Number($("setConcurrent").value), connections:Number($("setConns").value), limit_kbps:Number($("setLimit").value||0)});
  $("fLimit").textContent = r.settings.limit_kbps? r.settings.limit_kbps+" KB/s":"∞";
  toast("settings saved"); refresh();
};
document.addEventListener("keydown",e=>{
  const tag=(e.target.tagName||"").toLowerCase();
  if(tag==="input"||tag==="select"||tag==="textarea") return;
  const k=e.key.toLowerCase();
  if(k==="n"){ $("url").focus(); }
  else if(k==="p"){ $("pauseAll").click(); }
  else if(k==="r"){ $("resumeAll").click(); }
  else if(k==="c"){ $("clearDone").click(); }
  else if(k==="/"){ e.preventDefault(); $("search").focus(); }
});
refresh(); setInterval(refresh, 1000);
</script>
</body>
</html>
"""

SETUP_PAGE = """<!DOCTYPE html>
<html lang="en" dir="ltr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>YDM — Set up the browser extension</title>
<style>
:root{--bg:#050807;--card:#070d08;--line:#1d5c33;--txt:#c9f5d6;--mut:#5f8a6c;--acc:#39ff88;--ok:#39ff88}
*{box-sizing:border-box}body{margin:0;font-family:"JetBrains Mono",ui-monospace,Consolas,monospace;background:var(--bg);color:var(--txt)}
main{max-width:860px;margin:0 auto;padding:26px 18px}
h1{font-size:24px}h1 b{color:var(--acc)}h2{font-size:16px;margin:0 0 10px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:18px;margin-bottom:14px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:10px}
.bcard{border:1px solid var(--line);border-radius:10px;padding:14px;text-align:center;cursor:pointer;background:#050807}
.bcard:hover{border-color:var(--acc)}.bcard.sel{border-color:var(--acc);box-shadow:0 0 0 1px var(--acc)}
.bcard .nm{font-weight:700;margin-top:6px}.badge{font-size:11px;color:var(--ok)}
.badge.no{color:var(--mut)}
ol{margin:8px 0;padding-left:22px}ol li{margin:7px 0;line-height:1.45}
button{background:var(--acc);color:#04120a;border:0;border-radius:8px;padding:9px 16px;font-weight:700;cursor:pointer}
button.ghost{background:transparent;color:var(--txt);border:1px solid var(--line);font-weight:400}
.row{display:flex;gap:8px;flex-wrap:wrap;margin-top:12px}
.mut{color:var(--mut);font-size:13px}.path{word-break:break-all;background:#050807;border:1px solid var(--line);border-radius:8px;padding:8px 10px;font-size:13px}
#status{font-size:15px;margin-top:6px}.ok{color:var(--ok)}
</style></head><body>
<main>
<h1><b>YDM</b> is installed 🎉</h1>
<p class="mut">One last step: add the YDM extension to your browser so downloads and videos flow into YDM automatically.</p>
<div class="card">
 <h2>1. Choose your browser</h2>
 <div class="grid" id="browsers"></div>
</div>
<div class="card" id="stepsCard" style="display:none">
 <h2>2. Install the extension</h2>
 <p class="mut" id="opened"></p>
 <ol id="steps"></ol>
 <div class="path" id="folder"></div>
 <div class="row">
  <button class="ghost" onclick="prepare(current)">Open the extensions page again</button>
  <button class="ghost" onclick="openFolder()">Open the extension folder</button>
  <button class="ghost" onclick="copyPath()">Copy folder path</button>
 </div>
 <p class="mut">Browsers do not let apps install extensions silently — these clicks are the official way to add a local extension.</p>
</div>
<div class="card">
 <h2>3. Connection</h2>
 <div id="status">Waiting for the extension…</div>
 <div class="row">
  <button id="finish" onclick="finish()">Finish setup</button>
  <button class="ghost" onclick="location.href='/'">Skip for now</button>
 </div>
</div>
</main>
<script>
let current=null, folderPath='';
async function api(path,body){const r=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})});return r.json()}
async function load(){
 const r=await fetch('/api/setup/browsers');const d=await r.json();folderPath=d.extension_dir;
 document.getElementById('folder').textContent=folderPath;
 document.getElementById('browsers').innerHTML=d.browsers.map(b=>
  '<div class="bcard" id="bc-'+b.id+'" onclick="prepare(\\''+b.id+'\\')"><div style="font-size:30px">'+b.icon+'</div><div class="nm">'+b.name+'</div><div class="badge'+(b.installed?'':' no')+'">'+(b.installed?'Detected on this PC':'Not detected')+'</div></div>').join('');
 const first=d.browsers.find(b=>b.installed)||d.browsers[0];
 if(first)prepare(first.id);
 poll();
}
async function prepare(id){
 current=id;
 document.querySelectorAll('.bcard').forEach(e=>e.classList.remove('sel'));
 const el=document.getElementById('bc-'+id);if(el)el.classList.add('sel');
 const r=await api('/api/setup/prepare',{browser:id});
 document.getElementById('stepsCard').style.display='block';
 document.getElementById('opened').textContent=r.launched?('We opened '+r.name+' at its extensions page and the extension folder for you.'):('Open '+r.name+' and go to: '+r.page);
 document.getElementById('steps').innerHTML=r.steps.map(s=>'<li>'+s+'</li>').join('');
 folderPath=r.folder;document.getElementById('folder').textContent=folderPath;
}
async function openFolder(){await api('/api/setup/open-folder',{})}
async function copyPath(){try{await navigator.clipboard.writeText(folderPath)}catch(e){} }
async function poll(){
 try{const r=await fetch('/api/setup/status');const d=await r.json();
  document.getElementById('status').innerHTML=d.extension_seen?'<span class="ok">Extension connected ✓ — you are all set.</span>':'Waiting for the extension… (install it above, this page updates by itself)';
 }catch(e){}
 setTimeout(poll,2000);
}
async function finish(){await api('/api/setup/done',{});location.href='/'}
load();
</script></body></html>
"""


def make_handler(manager: Manager, store: SuggestionStore | None = None,
                 monitor: ClipboardMonitor | None = None):
    setup_state = {"ext_seen": os.path.isfile(os.path.join(manager.base_dir, ".ydm-ext-seen"))}

    def setup_done() -> bool:
        return os.path.isfile(os.path.join(manager.base_dir, ".ydm-setup-done"))

    def mark_setup_done() -> None:
        try:
            with open(os.path.join(manager.base_dir, ".ydm-setup-done"), "w") as fh:
                fh.write("done")
        except OSError:
            pass

    def mark_ext_seen(tag: str) -> None:
        if setup_state["ext_seen"]:
            return
        setup_state["ext_seen"] = True
        try:
            with open(os.path.join(manager.base_dir, ".ydm-ext-seen"), "w") as fh:
                fh.write(tag)
        except OSError:
            pass
        mark_setup_done()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _json(self, obj, code=200):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            # local server only; lets the browser extension talk to it
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.end_headers()
            self.wfile.write(body)

        def do_OPTIONS(self):
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.end_headers()

        def do_GET(self):
            origin = self.headers.get("Origin") or ""
            if origin.startswith(("chrome-extension://", "moz-extension://")):
                mark_ext_seen(origin)
            if self.path == "/":
                body = PAGE.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/setup":
                body = SETUP_PAGE.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/api/setup/browsers":
                self._json({"browsers": detect_browsers(),
                            "extension_dir": extension_dir(),
                            "platform": sys.platform})
            elif self.path == "/api/setup/status":
                self._json({"extension_seen": setup_state["ext_seen"],
                            "setup_done": setup_done()})
            elif self.path == "/api/list":
                self._json({"dir": manager.base_dir, "items": manager.list_items(),
                            "stats": manager.stats(), "settings": manager.load_settings()})
            elif self.path == "/api/ping":
                self._json({"ok": True, "app": "YDM", "version": VERSION,
                            "dir": manager.base_dir})
            elif self.path == "/api/suggestions":
                if store is None:
                    self._json({"suggestions": [], "clipboard": {"enabled": False, "available": False}})
                else:
                    self._json({
                        "suggestions": store.list(),
                        "clipboard": {"enabled": store.enabled,
                                      "available": bool(monitor and monitor.available),
                                      "backend": monitor.backend if monitor else "none"},
                    })
            else:
                self._json({"error": "not found"}, 404)

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            try:
                data = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                data = {}
            if self.path == "/api/add":
                url = (data.get("url") or "").strip()
                if not url.lower().startswith(("http://", "https://")):
                    return self._json({"error": "invalid url"}, 400)
                item = manager.add(url, connections=int(data.get("connections") or 8),
                                   limit_kbps=float(data.get("limit_kbps") or 0),
                                   start_at=data.get("start_at") or "",
                                   filename=data.get("filename") or "",
                                   referer=data.get("referer") or "",
                                   cookie=data.get("cookie") or "",
                                   quality=data.get("quality") or "best")
                return self._json({"ok": True, "item": item})
            if self.path == "/api/hls/info":
                url = (data.get("url") or "").strip()
                if not url.lower().startswith(("http://", "https://")):
                    return self._json({"error": "invalid url"}, 400)
                try:
                    info = hls_info(url, referer=data.get("referer") or None,
                                    cookie=data.get("cookie") or None)
                except Exception as exc:
                    return self._json({"error": str(exc)}, 502)
                return self._json({"ok": True, "info": info})
            if self.path == "/api/setup/extension-hello":
                mark_ext_seen(str(data.get("id") or "extension"))
                return self._json({"ok": True})
            if self.path == "/api/setup/prepare":
                bid = str(data.get("browser") or "chrome")
                browsers = {b["id"]: b for b in detect_browsers()}
                b = browsers.get(bid)
                if not b:
                    return self._json({"error": "unknown browser"}, 400)
                folder = extension_dir()
                launched = False
                if b["exe"]:
                    launched = _launch([b["exe"], b["page"]])
                open_folder(folder)
                copied = copy_to_clipboard(folder)
                return self._json({"ok": True, "browser": bid, "name": b["name"],
                                   "page": b["page"], "folder": folder,
                                   "steps": b["steps"], "launched": launched,
                                   "path_copied": copied,
                                   "installed": b["installed"]})
            if self.path == "/api/setup/open-folder":
                return self._json({"ok": open_folder(extension_dir()),
                                   "folder": extension_dir()})
            if self.path == "/api/setup/done":
                mark_setup_done()
                return self._json({"ok": True})
            if self.path == "/api/settings":
                if store is not None and "clipboard" in data:
                    store.set_enabled(bool(data["clipboard"]))
                s = manager.save_settings(data)
                return self._json({"ok": True, "clipboard": bool(store and store.enabled),
                                   "settings": s})
            if self.path == "/api/pause-all":
                return self._json({"ok": True, "count": manager.pause_all()})
            if self.path == "/api/resume-all":
                return self._json({"ok": True, "count": manager.resume_all()})
            if self.path == "/api/clear-done":
                return self._json({"ok": True, "count": manager.clear_done()})
            if self.path == "/api/open-folder":
                item = manager.items.get(str(data.get("id") or ""))
                if not item:
                    return self._json({"error": "item not found"}, 404)
                dest = item["dest"]
                target = dest if os.path.exists(dest) else os.path.dirname(dest)
                launched = open_folder(target)
                return self._json({"ok": True, "path": target, "launched": launched})
            if self.path.startswith("/api/suggestions/") and store is not None:
                parts = self.path.strip("/").split("/")
                if len(parts) == 4 and parts[3] in ("accept", "dismiss"):
                    sugg_id = parts[2]
                    if parts[3] == "dismiss":
                        return self._json({"ok": store.dismiss(sugg_id)})
                    sugg = store.accept(sugg_id)
                    if not sugg:
                        return self._json({"error": "suggestion not found"}, 404)
                    item = manager.add(sugg["url"],
                                       connections=int(data.get("connections") or 8),
                                       quality=data.get("quality") or "best")
                    return self._json({"ok": True, "item": item})
                return self._json({"error": "bad suggestion path"}, 400)
            actions = {"pause": manager.pause, "resume": manager.resume,
                       "cancel": manager.cancel, "remove": manager.remove}
            for name, fn in actions.items():
                if self.path == f"/api/{name}":
                    return self._json({"ok": fn(str(data.get("id") or ""))})
            return self._json({"error": "not found"}, 404)

    return Handler


def cli_serve(args) -> int:
    base = args.dir or os.path.join(app_base_dir(), "downloads")
    manager = Manager(base, max_concurrent=args.concurrent)
    store = SuggestionStore(manager.base_dir)
    if args.no_clipboard:
        store.set_enabled(False)
    monitor = ClipboardMonitor(store, manager.known_urls)
    monitor.start()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(manager, store, monitor))
    print(f"YDM running at http://127.0.0.1:{args.port}  (downloads -> {manager.base_dir})")
    if monitor.available:
        print(f"Clipboard monitor: {'on' if store.enabled else 'off'} (backend: {monitor.backend})")
    else:
        print("Clipboard monitor: unavailable on this system")
    print("Ctrl+C to stop.")
    if getattr(args, "open", False):
        target = "/" if os.path.isfile(os.path.join(manager.base_dir, ".ydm-setup-done")) else "/setup"
        threading.Timer(0.8, webbrowser.open,
                        args=[f"http://127.0.0.1:{args.port}{target}"]).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped. Queue saved; unfinished downloads can resume next start.")
    finally:
        monitor.stop()
    return 0


def cli_gui(args) -> int:
    import ydm_gui
    base = args.dir or os.path.join(os.path.expanduser("~"), "Downloads", "YDM")
    return ydm_gui.main(base)


def main() -> int:
    p = argparse.ArgumentParser(prog="ydm", description="YDM — Yaasir Download Manager")
    sub = p.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("download", help="download one URL")
    d.add_argument("url")
    d.add_argument("-o", "--output", default="")
    d.add_argument("-n", "--connections", type=int, default=8)
    d.add_argument("--limit", type=float, default=0, help="speed limit in KB/s (0 = unlimited)")
    d.add_argument("--sha256", default=None)
    d.add_argument("--referer", default="")
    d.add_argument("--cookie", default="", help="Cookie header value for gated downloads")
    d.add_argument("--quality", default="best", help="HLS quality: best, worst, or height like 720")
    d.set_defaults(fn=cli_download)
    s = sub.add_parser("serve", help="start the local web UI")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--dir", default="", help="downloads folder (default: ./downloads next to YDM)")
    s.add_argument("--concurrent", type=int, default=2)
    s.add_argument("--no-clipboard", action="store_true", help="start with clipboard monitor off")
    s.add_argument("--open", action="store_true", help="open the web UI in the browser")
    s.set_defaults(fn=cli_serve)
    g = sub.add_parser("gui", help="open the YDM desktop app window")
    g.add_argument("--dir", default="", help="downloads folder (default: ~/Downloads/YDM)")
    g.set_defaults(fn=cli_gui)
    argv = sys.argv[1:]
    if not argv:  # double-clicked .exe: open the desktop app (fallback: web UI)
        try:
            import tkinter  # noqa: F401
            argv = ["gui"]
        except Exception:
            argv = ["serve", "--open"]
    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
