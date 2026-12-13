"""Generate YDM extension icons (16/32/48/128 PNG) with the standard library only.

Usage: python extension/make_icons.py
Writes extension/icons/icon{16,32,48,128}.png — dark rounded square, orange
border and download arrow, white tray line.
"""
import os
import struct
import zlib

BG = (13, 17, 23, 255)
ORANGE = (240, 136, 62, 255)
WHITE = (230, 237, 243, 255)
CLEAR = (0, 0, 0, 0)


def pixel(x, y, s):
    """Color at (x, y) in an s×s icon. Coordinates normalized to 0..1."""
    u, v = x / s, y / s
    # rounded-square mask (radius 0.18)
    r = 0.18
    cx = min(max(u, r), 1 - r)
    cy = min(max(v, r), 1 - r)
    if (u - cx) ** 2 + (v - cy) ** 2 > r * r:
        return CLEAR
    # border
    edge = 0.055
    if u < edge or u > 1 - edge or v < edge or v > 1 - edge:
        return ORANGE
    # arrow shaft
    if 0.44 <= u <= 0.56 and 0.22 <= v <= 0.55:
        return ORANGE
    # arrow head (triangle widening downward to y=0.68)
    if 0.50 <= v <= 0.68:
        half = 0.06 + (v - 0.50) / 0.18 * 0.17
        if abs(u - 0.50) <= half:
            return ORANGE
    # tray line
    if 0.30 <= u <= 0.70 and 0.76 <= v <= 0.82:
        return WHITE
    return BG


def write_png(path, s):
    raw = bytearray()
    for y in range(s):
        raw.append(0)  # filter: none
        for x in range(s):
            raw.extend(pixel(x, y, s))

    def chunk(tag, data):
        c = struct.pack(">I", len(data)) + tag + data
        return c + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    png = b"\x89PNG\r\n\x1a\n"
    png += chunk(b"IHDR", struct.pack(">IIBBBBB", s, s, 8, 6, 0, 0, 0))
    png += chunk(b"IDAT", zlib.compress(bytes(raw), 9))
    png += chunk(b"IEND", b"")
    with open(path, "wb") as fh:
        fh.write(png)


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    out_dir = os.path.join(here, "icons")
    os.makedirs(out_dir, exist_ok=True)
    for s in (16, 32, 48, 128):
        write_png(os.path.join(out_dir, f"icon{s}.png"), s)
        print(f"icon{s}.png")


if __name__ == "__main__":
    main()
