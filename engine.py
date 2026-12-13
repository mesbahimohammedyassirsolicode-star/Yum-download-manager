"""YDM download engine — segmented downloads with dynamic splitting and resume.

Clean-room implementation written from scratch. No third-party code.
Uses only the Python standard library.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

CHUNK = 256 * 1024          # bytes per read
MIN_SPLIT = 512 * 1024      # smallest remaining range worth splitting
USER_AGENT = "YDM/0.2 (+https://example.invalid/ydm)"


class DownloadError(Exception):
    pass


class RangeNotSupported(Exception):
    pass


class RateLimiter:
    """Global token bucket. bytes_per_sec <= 0 means unlimited."""

    def __init__(self, bytes_per_sec: float = 0):
        self.rate = float(bytes_per_sec)
        self._tokens = 0.0
        self._last = time.monotonic()
        self._lock = threading.Lock()

    def wait(self, n: int) -> None:
        if self.rate <= 0:
            return
        while True:
            with self._lock:
                now = time.monotonic()
                self._tokens = min(self.rate, self._tokens + (now - self._last) * self.rate)
                self._last = now
                if self._tokens >= n:
                    self._tokens -= n
                    return
                deficit = n - self._tokens
            time.sleep(min(0.05, deficit / self.rate))


@dataclass
class Segment:
    start: int
    end: int          # inclusive
    done: int = 0
    active: bool = False

    @property
    def size(self) -> int:
        return self.end - self.start + 1

    @property
    def remaining(self) -> int:
        return self.size - self.done

    @property
    def complete(self) -> bool:
        return self.remaining <= 0

    @property
    def pos(self) -> int:
        return self.start + self.done

    def to_dict(self) -> dict:
        return {"start": self.start, "end": self.end, "done": self.done}

    @classmethod
    def from_dict(cls, d: dict) -> "Segment":
        return cls(start=d["start"], end=d["end"], done=d.get("done", 0))


def suggest_filename(url: str, content_disposition: str | None = None) -> str:
    name = None
    if content_disposition:
        m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', content_disposition, re.I)
        if m:
            name = urllib.parse.unquote(m.group(1)).strip()
    if not name:
        path = urllib.parse.urlparse(url).path
        name = urllib.parse.unquote(os.path.basename(path)) or "download"
    name = re.sub(r'[\\/:*?"<>|]', "_", name).strip() or "download"
    return name


class Download:
    def __init__(self, url: str, dest: str, connections: int = 8,
                 limit_bps: float = 0, sha256: str | None = None,
                 on_progress=None, referer: str | None = None,
                 cookie: str | None = None, extra_headers: dict | None = None):
        self.url = url
        self.referer = referer
        self.cookie = cookie  # memory only, never written to state files
        self.extra_headers = extra_headers or {}
        self.dest = os.path.abspath(dest)
        self.part_path = self.dest + ".part"
        self.state_path = self.dest + ".ydm.json"
        self.connections = max(1, min(32, int(connections)))
        self.limiter = RateLimiter(limit_bps)
        self.sha256 = sha256.lower() if sha256 else None
        self.on_progress = on_progress

        self.size: int | None = None
        self.etag: str | None = None
        self.last_modified: str | None = None
        self.accept_ranges = False
        self.segments: list[Segment] = []
        self.status = "idle"          # idle|downloading|paused|done|error
        self.error: str | None = None
        self.speed_bps = 0.0
        self.started_at: float | None = None

        self._lock = threading.Lock()
        self._pause = threading.Event()
        self._stop = threading.Event()
        self._range_failed = threading.Event()
        self._fatal_error: Exception | None = None
        self._last_save = 0.0
        self._last_progress = 0.0
        self._speed_samples: list[tuple[float, int]] = []

    # ---------- probing ----------
    def _request(self, method: str = "GET", range_header: str | None = None):
        req = urllib.request.Request(self.url, method=method)
        req.add_header("User-Agent", USER_AGENT)
        req.add_header("Accept-Encoding", "identity")
        if self.referer:
            req.add_header("Referer", self.referer)
        if self.cookie:
            req.add_header("Cookie", self.cookie)
        for key, value in self.extra_headers.items():
            req.add_header(key, value)
        if range_header:
            req.add_header("Range", range_header)
        return urllib.request.urlopen(req, timeout=30)

    def probe(self) -> None:
        """Learn size, range support and validators. Falls back gracefully."""
        try:
            with self._request("HEAD") as resp:
                self._read_probe_headers(resp.headers)
                if self.size is not None and self.accept_ranges:
                    return
        except Exception:
            pass
        # GET the first byte with a Range header.
        try:
            with self._request("GET", "bytes=0-0") as resp:
                self._read_probe_headers(resp.headers)
                cr = resp.headers.get("Content-Range", "")
                m = re.match(r"bytes\s+\d+-\d+/(\d+)", cr)
                if resp.status == 206 and m:
                    self.size = int(m.group(1))
                    self.accept_ranges = True
                elif resp.status == 200:
                    self.accept_ranges = False
                    cl = resp.headers.get("Content-Length")
                    self.size = int(cl) if cl and cl.isdigit() else self.size
                resp.read(1)
        except Exception as exc:
            raise DownloadError(f"probe failed: {exc}") from exc

    def _read_probe_headers(self, headers) -> None:
        cl = headers.get("Content-Length")
        if cl and cl.isdigit():
            self.size = int(cl)
        ar = (headers.get("Accept-Ranges") or "").lower()
        if "bytes" in ar:
            self.accept_ranges = True
        self.etag = headers.get("ETag") or self.etag
        self.last_modified = headers.get("Last-Modified") or self.last_modified

    # ---------- state ----------
    def save_state(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_save < 1.0:
            return
        self._last_save = now
        with self._lock:
            data = {
                "url": self.url,
                "size": self.size,
                "etag": self.etag,
                "last_modified": self.last_modified,
                "sha256": self.sha256,
                "referer": self.referer,
                "segments": [s.to_dict() for s in self.segments],
            }
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp, self.state_path)

    def _load_state(self) -> bool:
        if not (os.path.exists(self.state_path) and os.path.exists(self.part_path)):
            return False
        try:
            with open(self.state_path, encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:
            return False
        if data.get("url") != self.url:
            return False
        if self.size is not None and data.get("size") not in (None, self.size):
            return False
        if self.etag and data.get("etag") and data["etag"] != self.etag:
            return False
        segs = [Segment.from_dict(s) for s in data.get("segments", [])]
        if not segs:
            return False
        if self.size is not None and sum(s.size for s in segs) != self.size:
            return False
        if os.path.getsize(self.part_path) != (self.size or 0) and self.size:
            return False
        if not self.referer and data.get("referer"):
            self.referer = data["referer"]
        self.segments = segs
        return True

    # ---------- progress ----------
    @property
    def downloaded(self) -> int:
        with self._lock:
            return sum(s.done for s in self.segments)

    @property
    def progress(self) -> float:
        if not self.size:
            return 0.0
        return self.downloaded / self.size

    def _tick(self) -> None:
        now = time.monotonic()
        done = self.downloaded
        self._speed_samples.append((now, done))
        self._speed_samples = [(t, d) for t, d in self._speed_samples if now - t <= 3.0]
        if len(self._speed_samples) >= 2:
            t0, d0 = self._speed_samples[0]
            if now > t0:
                self.speed_bps = (done - d0) / (now - t0)
        self.save_state()
        if self.on_progress and now - self._last_progress >= 0.25:
            self._last_progress = now
            try:
                self.on_progress(self)
            except Exception:
                pass

    # ---------- control ----------
    def pause(self) -> None:
        self._pause.set()

    def cancel(self) -> None:
        self._stop.set()
        self._pause.set()

    # ---------- segmented download ----------
    def _initial_segments(self) -> list[Segment]:
        assert self.size is not None
        n = min(self.connections, max(1, self.size // MIN_SPLIT))
        seg_len = self.size // n
        segs = []
        start = 0
        for i in range(n):
            end = self.size - 1 if i == n - 1 else start + seg_len - 1
            segs.append(Segment(start=start, end=end))
            start = end + 1
        return segs

    def _claim_segment(self) -> Segment | None:
        with self._lock:
            for seg in self.segments:
                if not seg.complete and not seg.active:
                    seg.active = True
                    return seg
            return None

    def _try_split(self) -> None:
        """Split the largest remaining range in half (dynamic segmentation)."""
        with self._lock:
            best = None
            for seg in self.segments:
                if seg.remaining > MIN_SPLIT and (best is None or seg.remaining > best.remaining):
                    best = seg
            if best is None:
                return
            new_start = best.pos + best.remaining // 2
            if new_start > best.end:
                return
            new_seg = Segment(start=new_start, end=best.end)
            best.end = new_start - 1
            self.segments.append(new_seg)

    def _download_segment(self, seg: Segment) -> None:
        fh = open(self.part_path, "r+b")
        try:
            attempts = 0
            while not seg.complete:
                if self._pause.is_set() or self._stop.is_set():
                    return
                with self._lock:
                    start, end = seg.pos, seg.end
                try:
                    resp = self._request("GET", f"bytes={start}-{end}")
                    if resp.status != 206:
                        resp.close()
                        raise RangeNotSupported("server ignored Range header")
                    attempts = 0
                    with resp:
                        while True:
                            if self._pause.is_set() or self._stop.is_set():
                                return
                            with self._lock:
                                want = seg.end - seg.pos + 1
                            if want <= 0:
                                break
                            data = resp.read(min(CHUNK, want))
                            if not data:
                                break
                            self.limiter.wait(len(data))
                            with self._lock:
                                pos = seg.pos
                                # segment may have shrunk while reading
                                allowed = seg.end - pos + 1
                                if allowed <= 0:
                                    break
                                data = data[:allowed]
                                seg.done += len(data)
                            fh.seek(pos)
                            fh.write(data)
                            self._tick()
                except RangeNotSupported:
                    raise
                except Exception:
                    attempts += 1
                    if attempts > 5:
                        raise DownloadError(f"segment at {seg.pos} failed after retries")
                    time.sleep(min(4.0, 0.5 * (2 ** attempts)))
            fh.flush()
            os.fsync(fh.fileno())
        finally:
            fh.close()
            with self._lock:
                seg.active = False

    def _worker(self) -> None:
        while not self._pause.is_set() and not self._stop.is_set() \
                and not self._range_failed.is_set() and self._fatal_error is None:
            seg = self._claim_segment()
            if seg is None:
                # nothing free right now; try splitting, else check completion
                self._try_split()
                seg = self._claim_segment()
                if seg is None:
                    with self._lock:
                        all_done = all(s.complete for s in self.segments)
                    if all_done:
                        return
                    time.sleep(0.05)
                    continue
            try:
                self._download_segment(seg)
            except RangeNotSupported:
                self._range_failed.set()
                return
            except Exception as exc:  # fatal for the whole download
                self._fatal_error = exc
                return
            self._try_split()

    def _run_segmented(self) -> None:
        assert self.size is not None
        if not self._load_state():
            self.segments = self._initial_segments()
            with open(self.part_path, "wb") as fh:
                fh.truncate(self.size)
        self.save_state(force=True)
        n_workers = min(self.connections, max(1, len(self.segments)))
        threads = [threading.Thread(target=self._worker, daemon=True) for _ in range(n_workers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        if self._range_failed.is_set():
            raise RangeNotSupported("server ignored Range header")
        if self._fatal_error is not None:
            raise DownloadError(str(self._fatal_error))
        if self._stop.is_set():
            self.status = "cancelled"
            return
        if self._pause.is_set():
            self.status = "paused"
            self.save_state(force=True)
            return
        with self._lock:
            complete = all(s.complete for s in self.segments)
        if not complete:
            raise DownloadError("download ended incomplete")
        self._finish()

    # ---------- single-stream fallback ----------
    def _run_single(self) -> None:
        resume_from = 0
        if os.path.exists(self.part_path) and self.accept_ranges:
            resume_from = os.path.getsize(self.part_path)
        mode = "ab" if resume_from else "wb"
        headers = f"bytes={resume_from}-" if resume_from else None
        resp = self._request("GET", headers)
        if resume_from and resp.status != 206:
            resp.close()
            resume_from = 0
            mode = "wb"
            resp = self._request("GET")
        if self.size is None:
            cl = resp.headers.get("Content-Length")
            if cl and cl.isdigit():
                self.size = resume_from + int(cl)
        self.segments = [Segment(start=0, end=(self.size - 1) if self.size else 0, done=resume_from)]
        seg = self.segments[0]
        with resp, open(self.part_path, mode) as fh:
            while True:
                if self._pause.is_set() or self._stop.is_set():
                    self.status = "cancelled" if self._stop.is_set() else "paused"
                    return
                data = resp.read(CHUNK)
                if not data:
                    break
                self.limiter.wait(len(data))
                fh.write(data)
                with self._lock:
                    seg.done += len(data)
                    if self.size is None:
                        seg.end = seg.done - 1
                self._tick()
        if self.size is not None and seg.done < self.size:
            raise DownloadError("stream ended early")
        if self.size is None:
            self.size = seg.done
        self._finish()

    # ---------- finish ----------
    def _finish(self) -> None:
        actual = os.path.getsize(self.part_path)
        if self.size is not None and actual != self.size:
            raise DownloadError(f"size mismatch: got {actual}, expected {self.size}")
        if self.sha256:
            h = hashlib.sha256()
            with open(self.part_path, "rb") as fh:
                for block in iter(lambda: fh.read(1024 * 1024), b""):
                    h.update(block)
            if h.hexdigest().lower() != self.sha256:
                raise DownloadError("SHA-256 checksum mismatch")
        os.replace(self.part_path, self.dest)
        if os.path.exists(self.state_path):
            os.remove(self.state_path)
        self.status = "done"
        self.speed_bps = 0.0
        if self.on_progress:
            self.on_progress(self)

    # ---------- entry ----------
    def start(self) -> str:
        self._pause.clear()
        self._stop.clear()
        self._range_failed.clear()
        self._fatal_error = None
        self.status = "downloading"
        self.started_at = time.time()
        self.error = None
        os.makedirs(os.path.dirname(self.dest) or ".", exist_ok=True)
        try:
            self.probe()
            if self.size is not None and self.accept_ranges:
                self._run_segmented()
            else:
                self._run_single()
        except RangeNotSupported:
            self.accept_ranges = False
            self._run_single()
        except Exception as exc:
            self.status = "error"
            self.error = str(exc)
            self.save_state(force=True)
            raise
        return self.status


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PB"
