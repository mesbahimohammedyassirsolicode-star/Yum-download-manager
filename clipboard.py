"""YDM clipboard monitor — suggest downloads for file URLs copied to the clipboard.

Privacy: only downloadable-looking URLs are extracted. Raw clipboard text is
never stored, logged, or sent anywhere; dismissed URLs are remembered as
SHA-256 hashes. The monitor can be turned off in the web UI / settings.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse

from engine import suggest_filename
from hls import is_hls_url

DOWNLOADABLE_EXTS = {
    "zip", "rar", "7z", "tar", "gz", "bz2", "xz", "iso", "img", "bin", "dmg", "torrent",
    "exe", "msi", "apk", "deb", "rpm", "appimage",
    "mp4", "mkv", "webm", "mov", "avi", "m4v", "mp3", "wav", "flac", "ogg", "m4a", "aac",
    "pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "odt", "epub", "csv",
    "jpg", "jpeg", "png", "gif", "webp", "svg", "psd",
}

_URL_RE = re.compile(r"https?://[^\s<>\"'\)\]]+")
_TRAIL = ".,;:!?\"'"


def extract_urls(text: str) -> list[str]:
    urls = []
    for m in _URL_RE.finditer(text or ""):
        url = m.group(0).rstrip(_TRAIL)
        # trim unbalanced closing paren that regex kept in some cases
        while url.endswith(")") and url.count("(") < url.count(")"):
            url = url[:-1]
        if url not in urls:
            urls.append(url)
    return urls


def classify_url(url: str) -> str | None:
    if is_hls_url(url):
        return "hls"
    path = urllib.parse.urlparse(url).path.lower()
    ext = path.rsplit(".", 1)[-1] if "." in path.rsplit("/", 1)[-1] else ""
    if ext in DOWNLOADABLE_EXTS:
        return "file"
    return None


def url_hash(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()


# ------------------------------------------------------------------ readers
class FileClipboardReader:
    """Reads clipboard text from a file (YDM_CLIPBOARD_FILE) — test/headless hook."""

    def __init__(self, path: str):
        self.path = path
        self.backend = "file"
        self.available = True

    def read(self) -> str | None:
        try:
            with open(self.path, encoding="utf-8", errors="replace") as fh:
                return fh.read()
        except OSError:
            return None


class WindowsClipboardReader:
    def __init__(self):
        import ctypes
        self._ctypes = ctypes
        self._u32 = ctypes.windll.user32
        self._k32 = ctypes.windll.kernel32
        self.backend = "windows"
        self.available = True
        self._seq = None

    def read(self) -> str | None:
        ctypes = self._ctypes
        seq = self._u32.GetClipboardSequenceNumber()
        if seq == self._seq:
            return None  # unchanged: caller treats None as "nothing new"
        self._seq = seq
        if not self._u32.OpenClipboard(None):
            return None
        try:
            handle = self._u32.GetClipboardData(13)  # CF_UNICODETEXT
            if not handle:
                return ""
            ptr = self._k32.GlobalLock(handle)
            if not ptr:
                return ""
            try:
                return ctypes.wstring_at(ptr)
            finally:
                self._k32.GlobalUnlock(handle)
        finally:
            self._u32.CloseClipboard()


class TkClipboardReader:
    """Tk must be created in the thread that uses it (the monitor thread)."""

    def __init__(self):
        import tkinter
        self._tk = tkinter
        self._root = None
        self.backend = "tkinter"
        self.available = True

    def read(self) -> str | None:
        try:
            if self._root is None:
                self._root = self._tk.Tk()
                self._root.withdraw()
            self._root.update()
            return self._root.clipboard_get()
        except Exception:
            if self._root is None:
                self.available = False
            return None


class SubprocessClipboardReader:
    def __init__(self, cmd: list[str]):
        self.cmd = cmd
        self.backend = cmd[0]
        self.available = True

    def read(self) -> str | None:
        try:
            r = subprocess.run(self.cmd, capture_output=True, text=True, timeout=3)
            return r.stdout if r.returncode == 0 else None
        except Exception:
            return None


class NullClipboardReader:
    backend = "none"
    available = False

    def read(self) -> str | None:
        return None


def make_reader():
    env_file = os.environ.get("YDM_CLIPBOARD_FILE")
    if env_file:
        return FileClipboardReader(env_file)
    if sys.platform.startswith("win"):
        try:
            return WindowsClipboardReader()
        except Exception:
            pass
    try:
        import tkinter  # noqa: F401
        if sys.platform in ("win32", "darwin") or os.environ.get("DISPLAY"):
            return TkClipboardReader()
    except Exception:
        pass
    candidates = []
    if sys.platform == "darwin":
        candidates.append(["pbpaste"])
    candidates += [["wl-paste", "--no-newline"], ["xclip", "-o", "-selection", "clipboard"],
                   ["xsel", "--clipboard", "--output"]]
    import shutil
    for cmd in candidates:
        if shutil.which(cmd[0]):
            return SubprocessClipboardReader(cmd)
    return NullClipboardReader()


# ------------------------------------------------------------------ store
class SuggestionStore:
    def __init__(self, base_dir: str):
        self.path = os.path.join(base_dir, ".ydm-clipboard.json")
        self._lock = threading.Lock()
        self.enabled = True
        self.dismissed: set[str] = set()
        self.suggestions: list[dict] = []
        self._seq = 0
        self._load()

    def _load(self) -> None:
        try:
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
            self.enabled = bool(data.get("enabled", True))
            self.dismissed = set(data.get("dismissed") or [])
            self.suggestions = list(data.get("suggestions") or [])
            self._seq = int(data.get("seq") or len(self.suggestions))
        except Exception:
            pass

    def _save(self) -> None:
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"enabled": self.enabled, "dismissed": sorted(self.dismissed),
                       "suggestions": self.suggestions, "seq": self._seq}, fh)
        os.replace(tmp, self.path)

    def set_enabled(self, enabled: bool) -> None:
        with self._lock:
            self.enabled = bool(enabled)
            self._save()

    def consider_text(self, text: str, known_urls: set[str] | None = None) -> list[dict]:
        """Extract downloadable URLs from clipboard text; add new suggestions."""
        known_urls = known_urls or set()
        added = []
        with self._lock:
            pending_urls = {s["url"] for s in self.suggestions}
            for url in extract_urls(text):
                kind = classify_url(url)
                if not kind:
                    continue
                if url in pending_urls or url in known_urls:
                    continue
                if url_hash(url) in self.dismissed:
                    continue
                if len(self.suggestions) >= 10:
                    break
                self._seq += 1
                name = suggest_filename(url)
                if kind == "hls" and name.lower().endswith(".m3u8"):
                    name = name[:-5] + ".mp4"
                sugg = {"id": str(self._seq), "url": url, "filename": name,
                        "kind": kind, "added": time.time()}
                self.suggestions.append(sugg)
                pending_urls.add(url)
                added.append(sugg)
            if added:
                self._save()
        return added

    def list(self) -> list[dict]:
        with self._lock:
            return list(self.suggestions)

    def accept(self, sugg_id: str) -> dict | None:
        with self._lock:
            for i, s in enumerate(self.suggestions):
                if s["id"] == sugg_id:
                    gone = self.suggestions.pop(i)
                    self._save()
                    return gone
        return None

    def dismiss(self, sugg_id: str) -> bool:
        with self._lock:
            for i, s in enumerate(self.suggestions):
                if s["id"] == sugg_id:
                    self.dismissed.add(url_hash(s["url"]))
                    self.suggestions.pop(i)
                    self._save()
                    return True
        return False


# ------------------------------------------------------------------ monitor
class ClipboardMonitor(threading.Thread):
    def __init__(self, store: SuggestionStore, known_urls_fn, interval: float = 1.0):
        super().__init__(daemon=True, name="ydm-clipboard")
        self.store = store
        self.known_urls_fn = known_urls_fn
        self.interval = interval
        self.reader = make_reader()
        self._last_text: str | None = None
        self._stopped = threading.Event()

    @property
    def available(self) -> bool:
        return self.reader.available

    @property
    def backend(self) -> str:
        return self.reader.backend

    def stop(self) -> None:
        self._stopped.set()

    def poll_once(self) -> list[dict]:
        if not self.store.enabled or not self.reader.available:
            return []
        text = self.reader.read()
        if text is None or text == self._last_text:
            return []
        self._last_text = text
        return self.store.consider_text(text, self.known_urls_fn())

    def run(self) -> None:
        while not self._stopped.is_set():
            try:
                self.poll_once()
            except Exception:
                pass
            self._stopped.wait(self.interval)
