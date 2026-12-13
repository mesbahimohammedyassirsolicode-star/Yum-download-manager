"""YDM HLS engine — download unencrypted / AES-128 HLS streams.

Clean-room implementation, standard library only (optional pycryptodome /
cryptography used for AES when installed; a pure-Python AES-128 decryptor is
bundled as fallback). DRM-protected streams (Widevine, SAMPLE-AES, FairPlay)
are refused — this tool never circumvents DRM.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
import urllib.request

from engine import DownloadError, RateLimiter, USER_AGENT

# ---------------------------------------------------------------- AES-128
def _gf_mul(a: int, b: int) -> int:
    p = 0
    for _ in range(8):
        if b & 1:
            p ^= a
        hi = a & 0x80
        a = (a << 1) & 0xFF
        if hi:
            a ^= 0x1B
        b >>= 1
    return p


def _build_aes_tables():
    # log/exp tables for GF(2^8) with generator 0x03
    exp = [0] * 512
    log = [0] * 256
    x = 1
    for i in range(255):
        exp[i] = x
        log[x] = i
        x = _gf_mul(x, 0x03)
    for i in range(255, 512):
        exp[i] = exp[i - 255]

    def gf_inv(a: int) -> int:
        return 0 if a == 0 else exp[255 - log[a]]

    def affine(a: int) -> int:
        s = a
        for shift in (1, 2, 3, 4):
            s ^= ((a << shift) | (a >> (8 - shift))) & 0xFF
        return (s ^ 0x63) & 0xFF

    sbox = [affine(gf_inv(i)) for i in range(256)]
    inv_sbox = [0] * 256
    for i, v in enumerate(sbox):
        inv_sbox[v] = i

    def mul_table(c: int):
        return [_gf_mul(i, c) for i in range(256)]

    m9, m11, m13, m14 = mul_table(9), mul_table(11), mul_table(13), mul_table(14)
    # InvMixColumns tables (no S-box; substitution is a separate step)
    td0, td1, td2, td3 = [], [], [], []
    # Equivalent-inverse-cipher tables (InvSubBytes + InvMixColumns combined)
    ed0, ed1, ed2, ed3 = [], [], [], []
    for i in range(256):
        td0.append((m14[i] << 24) | (m9[i] << 16) | (m13[i] << 8) | m11[i])
        td1.append((m11[i] << 24) | (m14[i] << 16) | (m9[i] << 8) | m13[i])
        td2.append((m13[i] << 24) | (m11[i] << 16) | (m14[i] << 8) | m9[i])
        td3.append((m9[i] << 24) | (m13[i] << 16) | (m11[i] << 8) | m14[i])
        s = inv_sbox[i]
        ed0.append((m14[s] << 24) | (m9[s] << 16) | (m13[s] << 8) | m11[s])
        ed1.append((m11[s] << 24) | (m14[s] << 16) | (m9[s] << 8) | m13[s])
        ed2.append((m13[s] << 24) | (m11[s] << 16) | (m14[s] << 8) | m9[s])
        ed3.append((m9[s] << 24) | (m13[s] << 16) | (m11[s] << 8) | m14[s])
    return sbox, inv_sbox, td0, td1, td2, td3, ed0, ed1, ed2, ed3


_SBOX, _INV_SBOX, _TD0, _TD1, _TD2, _TD3, _ED0, _ED1, _ED2, _ED3 = _build_aes_tables()
_RCON = [0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36]


def _expand_key(key: bytes) -> list[int]:
    w = [int.from_bytes(key[i * 4:(i + 1) * 4], "big") for i in range(4)]
    for i in range(4, 44):
        temp = w[i - 1]
        if i % 4 == 0:
            rot = ((temp << 8) | (temp >> 24)) & 0xFFFFFFFF
            sub = (_SBOX[(rot >> 24) & 0xFF] << 24) | (_SBOX[(rot >> 16) & 0xFF] << 16) \
                | (_SBOX[(rot >> 8) & 0xFF] << 8) | _SBOX[rot & 0xFF]
            temp = sub ^ (_RCON[i // 4 - 1] << 24)
        w.append(w[i - 4] ^ temp)
    return w


def _decrypt_round_keys(w: list[int]) -> list[int]:
    """Equivalent inverse cipher: middle round keys through InvMixColumns."""
    dw = list(w)
    for rnd in range(1, 10):
        for c in range(4):
            x = w[rnd * 4 + c]
            dw[rnd * 4 + c] = _TD0[(x >> 24) & 0xFF] ^ _TD1[(x >> 16) & 0xFF] \
                ^ _TD2[(x >> 8) & 0xFF] ^ _TD3[x & 0xFF]
    return dw


def _aes_decrypt_block(block: bytes, w: list[int], dw: list[int]) -> bytes:
    t0 = int.from_bytes(block[0:4], "big") ^ w[40]
    t1 = int.from_bytes(block[4:8], "big") ^ w[41]
    t2 = int.from_bytes(block[8:12], "big") ^ w[42]
    t3 = int.from_bytes(block[12:16], "big") ^ w[43]
    E0, E1, E2, E3 = _ED0, _ED1, _ED2, _ED3
    for rnd in range(9, 0, -1):
        r = rnd * 4
        t0, t1, t2, t3 = (
            E0[(t0 >> 24) & 0xFF] ^ E1[(t3 >> 16) & 0xFF] ^ E2[(t2 >> 8) & 0xFF] ^ E3[t1 & 0xFF] ^ dw[r],
            E0[(t1 >> 24) & 0xFF] ^ E1[(t0 >> 16) & 0xFF] ^ E2[(t3 >> 8) & 0xFF] ^ E3[t2 & 0xFF] ^ dw[r + 1],
            E0[(t2 >> 24) & 0xFF] ^ E1[(t1 >> 16) & 0xFF] ^ E2[(t0 >> 8) & 0xFF] ^ E3[t3 & 0xFF] ^ dw[r + 2],
            E0[(t3 >> 24) & 0xFF] ^ E1[(t2 >> 16) & 0xFF] ^ E2[(t1 >> 8) & 0xFF] ^ E3[t0 & 0xFF] ^ dw[r + 3],
        )
    S = _INV_SBOX
    out = (
        ((S[(t0 >> 24) & 0xFF] << 24) | (S[(t3 >> 16) & 0xFF] << 16) | (S[(t2 >> 8) & 0xFF] << 8) | S[t1 & 0xFF]) ^ w[0],
        ((S[(t1 >> 24) & 0xFF] << 24) | (S[(t0 >> 16) & 0xFF] << 16) | (S[(t3 >> 8) & 0xFF] << 8) | S[t2 & 0xFF]) ^ w[1],
        ((S[(t2 >> 24) & 0xFF] << 24) | (S[(t1 >> 16) & 0xFF] << 16) | (S[(t0 >> 8) & 0xFF] << 8) | S[t3 & 0xFF]) ^ w[2],
        ((S[(t3 >> 24) & 0xFF] << 24) | (S[(t2 >> 16) & 0xFF] << 16) | (S[(t1 >> 8) & 0xFF] << 8) | S[t0 & 0xFF]) ^ w[3],
    )
    return b"".join(x.to_bytes(4, "big") for x in out)


def _aes_cbc_decrypt_pure(data: bytes, key: bytes, iv: bytes) -> bytes:
    w = _expand_key(key)
    dw = _decrypt_round_keys(w)
    out = bytearray()
    prev = iv
    for off in range(0, len(data) - 15, 16):
        block = data[off:off + 16]
        dec = _aes_decrypt_block(block, w, dw)
        out.extend(d ^ p for d, p in zip(dec, prev))
        prev = block
    return bytes(out)


def aes_cbc_decrypt(data: bytes, key: bytes, iv: bytes) -> bytes:
    """AES-128-CBC decrypt with PKCS#7 unpadding. Uses a fast library when present."""
    try:
        from Crypto.Cipher import AES  # type: ignore
        plain = AES.new(key, AES.MODE_CBC, iv).decrypt(data)
    except Exception:
        try:
            from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes  # type: ignore
            dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
            plain = dec.update(data) + dec.finalize()
        except Exception:
            plain = _aes_cbc_decrypt_pure(data, key, iv)
    if plain:
        pad = plain[-1]
        if 1 <= pad <= 16 and plain[-pad:] == bytes([pad]) * pad:
            plain = plain[:-pad]
    return plain


# ---------------------------------------------------------------- playlists
def _parse_attrs(text: str) -> dict:
    attrs = {}
    for m in re.finditer(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)', text):
        v = m.group(2)
        if v.startswith('"') and v.endswith('"'):
            v = v[1:-1]
        attrs[m.group(1)] = v
    return attrs


def is_hls_url(url: str) -> bool:
    return urllib.parse.urlparse(url).path.lower().endswith(".m3u8")


def is_hls_content_type(ct: str | None) -> bool:
    return bool(ct) and ("mpegurl" in ct.lower() or "m3u8" in ct.lower())


def parse_playlist(text: str, base_url: str) -> dict:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines or lines[0] != "#EXTM3U":
        raise DownloadError("not an HLS playlist")
    if any(ln.startswith("#EXT-X-STREAM-INF") for ln in lines):
        return _parse_master(lines, base_url)
    return _parse_media(lines, base_url)


def _parse_master(lines, base_url) -> dict:
    variants = []
    audio = {}
    pending = None
    for ln in lines:
        if ln.startswith("#EXT-X-MEDIA:"):
            a = _parse_attrs(ln.split(":", 1)[1])
            if a.get("TYPE") == "AUDIO" and a.get("URI"):
                audio.setdefault(a.get("GROUP-ID", ""), []).append({
                    "name": a.get("NAME", ""), "language": a.get("LANGUAGE", ""),
                    "url": urllib.parse.urljoin(base_url, a["URI"]),
                    "default": a.get("DEFAULT") == "YES",
                })
        elif ln.startswith("#EXT-X-STREAM-INF:"):
            a = _parse_attrs(ln.split(":", 1)[1])
            res = a.get("RESOLUTION", "")
            width = height = None
            m = re.match(r"(\d+)x(\d+)", res)
            if m:
                width, height = int(m.group(1)), int(m.group(2))
            pending = {
                "bandwidth": int(a["BANDWIDTH"]) if a.get("BANDWIDTH", "").isdigit() else None,
                "average_bandwidth": int(a["AVERAGE-BANDWIDTH"]) if a.get("AVERAGE-BANDWIDTH", "").isdigit() else None,
                "width": width, "height": height, "resolution": res or None,
                "codecs": a.get("CODECS", ""), "audio_group": a.get("AUDIO", ""),
                "frame_rate": a.get("FRAME-RATE", ""),
            }
        elif pending is not None and not ln.startswith("#"):
            pending["url"] = urllib.parse.urljoin(base_url, ln)
            variants.append(pending)
            pending = None
    variants.sort(key=lambda v: v["bandwidth"] or 0, reverse=True)
    return {"is_master": True, "variants": variants, "audio": audio}


def _parse_media(lines, base_url) -> dict:
    segments = []
    sequence = 0
    target = None
    is_live = True
    total_duration = 0.0
    current_key = None
    current_map = None
    pending_duration = None
    pending_byterange = None
    last_byterange_end = {}

    for ln in lines:
        if ln.startswith("#EXT-X-TARGETDURATION:"):
            try:
                target = float(ln.split(":", 1)[1])
            except ValueError:
                pass
        elif ln.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            sequence = int(ln.split(":", 1)[1])
        elif ln.startswith("#EXT-X-ENDLIST"):
            is_live = False
        elif ln.startswith("#EXT-X-KEY:"):
            a = _parse_attrs(ln.split(":", 1)[1])
            method = a.get("METHOD", "NONE")
            if method == "NONE":
                current_key = None
            elif method == "AES-128":
                iv = None
                if a.get("IV"):
                    iv_hex = a["IV"].lower().replace("0x", "").rjust(32, "0")
                    iv = bytes.fromhex(iv_hex)
                current_key = {"method": method,
                               "uri": urllib.parse.urljoin(base_url, a.get("URI", "")),
                               "iv": iv}
            else:
                raise DownloadError(f"DRM/unsupported encryption method: {method}")
            keyformat = a.get("KEYFORMAT", "identity")
            if keyformat not in ("identity", ""):
                raise DownloadError(f"DRM-protected stream (KEYFORMAT={keyformat}) not supported")
        elif ln.startswith("#EXT-X-MAP:"):
            a = _parse_attrs(ln.split(":", 1)[1])
            br = None
            if a.get("BYTERANGE"):
                m = re.match(r"(\d+)(?:@(\d+))?", a["BYTERANGE"])
                if m:
                    br = (int(m.group(1)), int(m.group(2) or 0))
            current_map = {"url": urllib.parse.urljoin(base_url, a.get("URI", "")), "byterange": br}
        elif ln.startswith("#EXTINF:"):
            try:
                pending_duration = float(ln.split(":", 1)[1].split(",")[0])
            except ValueError:
                pending_duration = 0.0
        elif ln.startswith("#EXT-X-BYTERANGE:"):
            m = re.match(r"(\d+)(?:@(\d+))?", ln.split(":", 1)[1])
            if m:
                pending_byterange = (int(m.group(1)), int(m.group(2)) if m.group(2) else None)
        elif not ln.startswith("#"):
            url = urllib.parse.urljoin(base_url, ln)
            br = None
            if pending_byterange:
                length, offset = pending_byterange
                if offset is None:
                    offset = last_byterange_end.get(url, 0)
                br = (length, offset)
                last_byterange_end[url] = offset + length
            segments.append({
                "url": url, "duration": pending_duration or 0.0,
                "sequence": sequence, "byterange": br,
                "key": dict(current_key) if current_key else None,
                "map": dict(current_map) if current_map else None,
            })
            total_duration += pending_duration or 0.0
            sequence += 1
            pending_duration = None
            pending_byterange = None
    return {"is_master": False, "segments": segments, "target_duration": target,
            "is_live": is_live, "total_duration": total_duration}


def choose_variant(variants: list[dict], quality) -> dict:
    if not variants:
        raise DownloadError("master playlist has no variants")
    if quality in (None, "", "best"):
        return max(variants, key=lambda v: v["bandwidth"] or 0)
    if quality == "worst":
        return min(variants, key=lambda v: v["bandwidth"] or 0)
    try:
        q = int(quality)
    except (TypeError, ValueError):
        return max(variants, key=lambda v: v["bandwidth"] or 0)
    if q <= 4320 and any(v["height"] for v in variants):  # treat as target height
        with_h = [v for v in variants if v["height"]]
        return min(with_h, key=lambda v: (abs(v["height"] - q), -(v["bandwidth"] or 0)))
    return min(variants, key=lambda v: abs((v["bandwidth"] or 0) - q))


# ---------------------------------------------------------------- downloader
class HLSDownload:
    def __init__(self, url: str, dest: str, connections: int = 8,
                 limit_bps: float = 0, quality="best", on_progress=None,
                 referer: str | None = None, cookie: str | None = None,
                 extra_headers: dict | None = None, remux: bool = True):
        self.url = url
        self.dest = os.path.abspath(dest)
        self.tmp_dir = self.dest + ".hls"
        self.state_path = os.path.join(self.tmp_dir, "state.json")
        self.connections = max(1, min(32, int(connections)))
        self.limiter = RateLimiter(limit_bps)
        self.quality = quality
        self.on_progress = on_progress
        self.referer = referer
        self.cookie = cookie
        self.extra_headers = extra_headers or {}
        self.remux = remux

        self.size: int | None = None
        self.segments: list[dict] = []
        self.status = "idle"
        self.error: str | None = None
        self.speed_bps = 0.0
        self.is_live = False
        self.variant = None
        self.total_duration = 0.0

        self._pause = threading.Event()
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._done_bytes = 0
        self._done_weight = 0.0
        self._total_weight = 0.0
        self._key_cache: dict[str, bytes] = {}
        self._speed_samples: list[tuple[float, int]] = []
        self._last_progress = 0.0
        self._fatal: Exception | None = None

    # -- http helpers
    def _open(self, url: str, range_header: str | None = None):
        req = urllib.request.Request(url, method="GET")
        req.add_header("User-Agent", USER_AGENT)
        req.add_header("Accept-Encoding", "identity")
        if self.referer:
            req.add_header("Referer", self.referer)
        if self.cookie:
            req.add_header("Cookie", self.cookie)
        for k, v in self.extra_headers.items():
            req.add_header(k, v)
        if range_header:
            req.add_header("Range", range_header)
        return urllib.request.urlopen(req, timeout=30)

    def fetch_text(self, url: str) -> str:
        with self._open(url) as resp:
            return resp.read().decode("utf-8", "replace")

    def fetch_bytes(self, url: str, byterange=None) -> bytes:
        rh = None
        if byterange:
            length, offset = byterange
            rh = f"bytes={offset}-{offset + length - 1}"
        with self._open(url, rh) as resp:
            data = resp.read()
        if byterange and len(data) > byterange[0]:
            data = data[:byterange[0]]
        return data

    def get_key(self, uri: str) -> bytes:
        if uri not in self._key_cache:
            key = self.fetch_bytes(uri)
            if len(key) != 16:
                raise DownloadError(f"invalid AES key length {len(key)}")
            self._key_cache[uri] = key
        return self._key_cache[uri]

    # -- info / probe
    def probe(self) -> dict:
        text = self.fetch_text(self.url)
        pl = parse_playlist(text, self.url)
        if pl["is_master"]:
            self.variant = choose_variant(pl["variants"], self.quality)
            media = parse_playlist(self.fetch_text(self.variant["url"]), self.variant["url"])
        else:
            self.variant = {"url": self.url, "bandwidth": None, "height": None, "audio_group": ""}
            media = pl
        self._media = media
        self.segments = media["segments"]
        self.is_live = media["is_live"]
        self.total_duration = media["total_duration"]
        self._total_weight = sum(s["duration"] or 1.0 for s in self.segments) or 1.0
        bw = (self.variant or {}).get("bandwidth")
        if bw and self.total_duration:
            self.size = int(bw * self.total_duration / 8)
        # separate audio rendition?
        self._audio_media = None
        group = (self.variant or {}).get("audio_group") or ""
        if pl["is_master"] and group and pl.get("audio", {}).get(group):
            renditions = pl["audio"][group]
            chosen = next((r for r in renditions if r["default"]), renditions[0])
            self._audio_media = parse_playlist(self.fetch_text(chosen["url"]), chosen["url"])
        return pl

    # -- progress
    @property
    def downloaded(self) -> int:
        return self._done_bytes

    @property
    def progress(self) -> float:
        if self.status == "done":
            return 1.0
        if not self._total_weight:
            return 0.0
        return min(1.0, self._done_weight / self._total_weight)

    def _tick(self) -> None:
        now = time.monotonic()
        self._speed_samples.append((now, self._done_bytes))
        self._speed_samples = [(t, d) for t, d in self._speed_samples if now - t <= 3.0]
        if len(self._speed_samples) >= 2:
            t0, d0 = self._speed_samples[0]
            if now > t0:
                self.speed_bps = (self._done_bytes - d0) / (now - t0)
        if self.on_progress and now - self._last_progress >= 0.25:
            self._last_progress = now
            try:
                self.on_progress(self)
            except Exception:
                pass

    def pause(self) -> None:
        self._pause.set()

    def cancel(self) -> None:
        self._stop.set()
        self._pause.set()

    # -- state
    def _save_state(self, done_map: dict) -> None:
        os.makedirs(self.tmp_dir, exist_ok=True)
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"variant_url": (self.variant or {}).get("url"), "done": done_map}, fh)
        os.replace(tmp, self.state_path)

    def _load_state(self) -> dict:
        if not os.path.exists(self.state_path):
            return {}
        try:
            with open(self.state_path, encoding="utf-8") as fh:
                data = json.load(fh)
            if data.get("variant_url") != (self.variant or {}).get("url"):
                return {}
            return data.get("done") or {}
        except Exception:
            return {}

    # -- segment download
    def _segment_path(self, kind: str, idx: int) -> str:
        return os.path.join(self.tmp_dir, f"{kind}{idx:05d}.seg")

    def _download_one(self, kind: str, idx: int, seg: dict) -> int:
        path = self._segment_path(kind, idx)
        data = self.fetch_bytes(seg["url"], seg.get("byterange"))
        self.limiter.wait(len(data))
        key = seg.get("key")
        if key:
            iv = key["iv"] if key.get("iv") else int(seg["sequence"]).to_bytes(16, "big")
            data = aes_cbc_decrypt(data, self.get_key(key["uri"]), iv)
        tmp = path + ".tmp"
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
        return len(data)

    def _download_track(self, kind: str, segments: list[dict], done_map: dict) -> None:
        queue = []
        for idx, seg in enumerate(segments):
            path = self._segment_path(kind, idx)
            key = f"{kind}{idx}"
            if key in done_map and os.path.exists(path) and os.path.getsize(path) == done_map[key]:
                with self._lock:
                    self._done_bytes += done_map[key]
                    if kind == "v":
                        self._done_weight += seg["duration"] or 1.0
                continue
            queue.append((idx, seg))
        self._tick()

        def worker():
            while queue and not self._pause.is_set() and not self._stop.is_set() and self._fatal is None:
                with self._lock:
                    if not queue:
                        return
                    idx, seg = queue.pop(0)
                try:
                    attempts = 0
                    while True:
                        try:
                            n = self._download_one(kind, idx, seg)
                            break
                        except Exception:
                            attempts += 1
                            if attempts > 4:
                                raise
                            time.sleep(min(3.0, 0.4 * (2 ** attempts)))
                except Exception as exc:
                    self._fatal = exc
                    return
                with self._lock:
                    done_map[f"{kind}{idx}"] = n
                    self._done_bytes += n
                    if kind == "v":
                        self._done_weight += seg["duration"] or 1.0
                    self._save_state(done_map)
                self._tick()

        threads = [threading.Thread(target=worker, daemon=True)
                   for _ in range(min(self.connections, max(1, len(queue))))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        if self._fatal is not None:
            raise DownloadError(f"HLS segment failed: {self._fatal}")

    def _merge_track(self, kind: str, segments: list[dict], out_path: str) -> None:
        with open(out_path, "wb") as out:
            first_map = segments[0].get("map") if segments else None
            if first_map:
                out.write(self.fetch_bytes(first_map["url"], first_map.get("byterange")))
            seen_maps = {id(first_map)} if first_map else set()
            for idx, seg in enumerate(segments):
                mp = seg.get("map")
                if mp and id(mp) not in seen_maps and idx > 0:
                    # mid-stream init change (rare): include new init segment
                    out.write(self.fetch_bytes(mp["url"], mp.get("byterange")))
                    seen_maps.add(id(mp))
                with open(self._segment_path(kind, idx), "rb") as fh:
                    shutil.copyfileobj(fh, out, 1024 * 256)

    def _finish(self) -> None:
        os.makedirs(os.path.dirname(self.dest) or ".", exist_ok=True)
        has_map = bool(self.segments and self.segments[0].get("map"))
        merged_v = os.path.join(self.tmp_dir, "merged_v.bin")
        self._merge_track("v", self.segments, merged_v)
        merged_a = None
        if self._audio_media:
            merged_a = os.path.join(self.tmp_dir, "merged_a.bin")
            self._merge_track("a", self._audio_media["segments"], merged_a)

        base, _ext = os.path.splitext(self.dest)
        ffmpeg = shutil.which("ffmpeg") if self.remux else None
        final = None
        if has_map and not merged_a:
            final = base + ".mp4"
            shutil.copyfile(merged_v, final)
        elif ffmpeg:
            final = base + ".mp4"
            cmd = [ffmpeg, "-y", "-v", "error", "-i", merged_v]
            if merged_a:
                cmd += ["-i", merged_a, "-map", "0:v:0", "-map", "1:a:0"]
            cmd += ["-c", "copy"]
            if not has_map:
                cmd += ["-bsf:a", "aac_adtstoasc"]
            cmd += [final]
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
            if r.returncode != 0 or not os.path.exists(final) or os.path.getsize(final) == 0:
                final = None
        if final is None:
            final = base + (".mp4" if has_map else ".ts")
            shutil.copyfile(merged_v, final)
            if merged_a:
                shutil.copyfile(merged_a, base + ".audio.ts")
        self.dest = final
        self.size = os.path.getsize(final)
        shutil.rmtree(self.tmp_dir, ignore_errors=True)
        self.status = "done"
        self.speed_bps = 0.0
        if self.on_progress:
            self.on_progress(self)

    def start(self) -> str:
        self._pause.clear()
        self._stop.clear()
        self._fatal = None
        self.status = "downloading"
        self.error = None
        self._done_bytes = 0
        self._done_weight = 0.0
        try:
            self.probe()
            if not self.segments:
                raise DownloadError("HLS playlist has no segments")
            os.makedirs(self.tmp_dir, exist_ok=True)
            done_map = self._load_state()
            self._download_track("v", self.segments, done_map)
            if self._stop.is_set():
                self.status = "cancelled"
                return self.status
            if self._pause.is_set():
                self.status = "paused"
                return self.status
            if self._audio_media:
                self._download_track("a", self._audio_media["segments"], done_map)
                if self._pause.is_set() or self._stop.is_set():
                    self.status = "cancelled" if self._stop.is_set() else "paused"
                    return self.status
            self._finish()
        except Exception as exc:
            self.status = "error"
            self.error = str(exc)
            raise
        return self.status


def hls_info(url: str, referer: str | None = None, cookie: str | None = None) -> dict:
    """Fetch playlist metadata for quality pickers (no download)."""
    probe = HLSDownload(url, os.devnull, referer=referer, cookie=cookie)
    text = probe.fetch_text(url)
    pl = parse_playlist(text, url)
    if not pl["is_master"]:
        return {"is_master": False, "is_live": pl["is_live"],
                "duration": pl["total_duration"], "segments": len(pl["segments"]),
                "variants": [{"url": url, "bandwidth": None, "height": None,
                              "resolution": None, "codecs": ""}]}
    return {"is_master": True, "is_live": False, "duration": None,
            "variants": [{k: v.get(k) for k in ("url", "bandwidth", "height", "resolution", "codecs")}
                         for v in pl["variants"]]}
