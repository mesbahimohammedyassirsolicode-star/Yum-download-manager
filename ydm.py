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

VERSION = "0.7"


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
<html lang="en" dir="ltr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>YDM — Download Manager</title>
<style>
:root{--bg:#0d1117;--card:#161b22;--line:#30363d;--txt:#e6edf3;--mut:#8b949e;--acc:#f0883e;--ok:#3fb950;--bad:#f85149}
*{box-sizing:border-box}body{margin:0;font-family:system-ui,Segoe UI,Tahoma,sans-serif;background:var(--bg);color:var(--txt)}
header{padding:18px 22px;border-bottom:1px solid var(--line);display:flex;justify-content:space-between;align-items:center}
h1{font-size:20px;margin:0}h1 b{color:var(--acc)}
main{max-width:920px;margin:0 auto;padding:18px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px;margin-bottom:14px}
.row{display:flex;gap:8px;flex-wrap:wrap}
input,select{background:#0d1117;border:1px solid var(--line);color:var(--txt);border-radius:8px;padding:9px 11px;font-size:14px}
input[type=url]{flex:1;min-width:260px;direction:ltr;text-align:left}
button{background:var(--acc);color:#14100c;border:0;border-radius:8px;padding:9px 16px;font-weight:700;cursor:pointer}
button.ghost{background:transparent;color:var(--txt);border:1px solid var(--line);font-weight:400;padding:5px 10px;font-size:13px}
label{font-size:12px;color:var(--mut);display:block;margin-bottom:3px}
.name{font-weight:700;word-break:break-all}
.meta{color:var(--mut);font-size:13px;margin-top:3px}
.bar{height:10px;background:#0d1117;border:1px solid var(--line);border-radius:6px;overflow:hidden;margin:10px 0 6px}
.bar>i{display:block;height:100%;background:var(--acc);width:0%}
.st-done{color:var(--ok)}.st-error,.st-cancelled{color:var(--bad)}.st-downloading{color:var(--acc)}
.actions{display:flex;gap:6px;margin-top:8px;flex-wrap:wrap}
.segs{display:flex;gap:2px;margin-top:6px}.segs i{height:5px;flex:1;background:#30363d;border-radius:2px}
.segs i.on{background:var(--ok)}
</style></head><body>
<header><h1><b>YDM</b> Your download manager</h1><span><a href="/setup" style="color:#f0883e;font-size:13px;margin-right:14px">Extension setup</a><span class="meta" id="dir"></span></span></header>
<main>
<div class="card">
 <div class="row">
  <input type="url" id="url" placeholder="https://example.com/file.zip">
  <button onclick="add()">Add download</button>
 </div>
 <div class="row" style="margin-top:10px">
  <div><label>Parallel connections</label><select id="conn"><option>4</option><option selected>8</option><option>16</option><option>32</option></select></div>
  <div><label>Speed limit KB/s (0 = unlimited)</label><input type="number" id="limit" value="0" min="0" style="width:130px"></div>
  <div><label>Start at (optional)</label><input type="time" id="startat"></div>
  <div><label>HLS quality</label><select id="quality"><option value="best">Best</option><option value="1080">1080</option><option value="720">720</option><option value="480">480</option><option value="360">360</option><option value="worst">Lightest</option></select></div>
 </div>
 <label style="display:block;margin-top:10px;font-size:13px;color:#8b949e"><input type="checkbox" id="clip" style="width:auto" onchange="setClip(this.checked)"> Clipboard monitor: suggest a download when you copy a file link</label>
</div>
<div id="sugg"></div>
<div id="list"></div>
</main>
<script>
const $=id=>document.getElementById(id);
const human=n=>{const u=['B','KB','MB','GB','TB'];let i=0;while(n>=1024&&i<4){n/=1024;i++}return n.toFixed(1)+' '+u[i]};
const stEn={downloading:'Downloading',paused:'Paused',queued:'Queued',done:'Done',error:'Error',cancelled:'Cancelled',idle:'—'};
async function api(path,body){const r=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})});return r.json()}
async function add(){const url=$('url').value.trim();if(!url)return;await api('/api/add',{url,connections:+$('conn').value,limit_kbps:+$('limit').value,start_at:$('startat').value,quality:$('quality').value});$('url').value='';refresh()}
async function act(a,id){await api('/api/'+a,{id});refresh()}
async function setClip(on){await api('/api/settings',{clipboard:on});refresh()}
async function suggAct(id,a){await api('/api/suggestions/'+id+'/'+a,{});refresh()}
function renderSugg(r){
 const c=r.clipboard||{};const cb=$('clip');if(cb&&document.activeElement!==cb)cb.checked=!!c.enabled;
 const s=r.suggestions||[];if(!s.length){$('sugg').innerHTML='';return}
 $('sugg').innerHTML=s.map(x=>'<div class="card" style="border-color:#f0883e"><div class="name">📋 Clipboard link: '+x.filename+(x.kind==='hls'?' (HLS)':'')+'</div>'
  +'<div class="meta" style="word-break:break-all">'+x.url+'</div>'
  +'<div class="acts"><button onclick="suggAct(\\''+x.id+'\\',\\'accept\\')">Download</button><button onclick="suggAct(\\''+x.id+'\\',\\'dismiss\\')">Dismiss</button></div></div>').join('')
}
async function refresh(){
 try{const sr=await fetch('/api/suggestions');renderSugg(await sr.json())}catch(e){}
 const r=await fetch('/api/list');const d=await r.json();$('dir').textContent=d.dir;
 $('list').innerHTML=d.items.map(it=>{
  const pct=Math.round((it.progress||0)*100);
  const eta=it.speed_bps>0&&it.size?(' · ~'+Math.max(0,Math.round((it.size-it.downloaded)/it.speed_bps))+'s left'):'';
  const segs=it.segments?('<div class="segs">'+Array.from({length:Math.min(it.segments,32)},(_,i)=>'<i class="'+(i<it.segments*pct/100?'on':'')+'"></i>').join('')+'</div>'):'';
  return '<div class="card"><div class="name">'+it.filename+'</div>'
  +'<div class="meta">'+it.category+(it.kind==='hls'?' · HLS':'')+(it.variant_height?(' · '+it.variant_height+'p'):'')+(it.is_live?' · live (snapshot)':'')+' · <span class="st-'+it.status+'">'+(stEn[it.status]||it.status)+'</span>'
  +(it.size?(' · '+human(it.downloaded)+' / '+human(it.size)):'')
  +(it.speed_bps?(' · '+human(it.speed_bps)+'/s'):'')+eta
  +(it.start_at?(' · starts '+it.start_at):'')+(it.error?(' · '+it.error):'')+'</div>'
  +'<div class="bar"><i style="width:'+pct+'%"></i></div><div class="meta">'+pct+'%</div>'+segs
  +'<div class="actions">'
  +(it.status==='downloading'?'<button class="ghost" onclick="act(\\'pause\\',\\''+it.id+'\\')">Pause</button>':'')
  +(['paused','error','cancelled'].includes(it.status)?'<button class="ghost" onclick="act(\\'resume\\',\\''+it.id+'\\')">Resume</button>':'')
  +(['downloading','queued','paused'].includes(it.status)?'<button class="ghost" onclick="act(\\'cancel\\',\\''+it.id+'\\')">Cancel</button>':'')
  +'<button class="ghost" onclick="act(\\'remove\\',\\''+it.id+'\\')">Remove</button>'
  +'</div><div class="meta" style="direction:ltr;text-align:left">'+it.dest+'</div></div>'}).join('')||'<div class="card">No downloads yet.</div>';
}
refresh();setInterval(refresh,1000);
</script></body></html>"""


SETUP_PAGE = """<!DOCTYPE html>
<html lang="en" dir="ltr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>YDM — Set up the browser extension</title>
<style>
:root{--bg:#0d1117;--card:#161b22;--line:#30363d;--txt:#e6edf3;--mut:#8b949e;--acc:#f0883e;--ok:#3fb950}
*{box-sizing:border-box}body{margin:0;font-family:system-ui,Segoe UI,Tahoma,sans-serif;background:var(--bg);color:var(--txt)}
main{max-width:860px;margin:0 auto;padding:26px 18px}
h1{font-size:24px}h1 b{color:var(--acc)}h2{font-size:16px;margin:0 0 10px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:18px;margin-bottom:14px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:10px}
.bcard{border:1px solid var(--line);border-radius:10px;padding:14px;text-align:center;cursor:pointer;background:#0d1117}
.bcard:hover{border-color:var(--acc)}.bcard.sel{border-color:var(--acc);box-shadow:0 0 0 1px var(--acc)}
.bcard .nm{font-weight:700;margin-top:6px}.badge{font-size:11px;color:var(--ok)}
.badge.no{color:var(--mut)}
ol{margin:8px 0;padding-left:22px}ol li{margin:7px 0;line-height:1.45}
button{background:var(--acc);color:#14100c;border:0;border-radius:8px;padding:9px 16px;font-weight:700;cursor:pointer}
button.ghost{background:transparent;color:var(--txt);border:1px solid var(--line);font-weight:400}
.row{display:flex;gap:8px;flex-wrap:wrap;margin-top:12px}
.mut{color:var(--mut);font-size:13px}.path{word-break:break-all;background:#0d1117;border:1px solid var(--line);border-radius:8px;padding:8px 10px;font-size:13px}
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
                self._json({"dir": manager.base_dir, "items": manager.list_items()})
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
                return self._json({"ok": True, "clipboard": bool(store and store.enabled)})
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
    argv = sys.argv[1:]
    if not argv:  # double-clicked .exe: serve and open the UI
        argv = ["serve", "--open"]
    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
