"""Draw Spark Swapper's icon (the page's favicon: an evergreen disc with a white bolt) into a Windows .ico.

    python make-icon.py SparkSwapper.ico

Standard library only, so build-msi.ps1 runs it with the embeddable Python it's packaging. Each size is drawn
with 4x4 supersampling and stored as a PNG inside the .ico (Windows Vista and newer read those)."""
from __future__ import annotations

import struct
import sys
import zlib

SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)
EVERGREEN = (0x2E, 0x6B, 0x55)   # #2e6b55, the page's --accent and its favicon: change all three together
WHITE = (0xFF, 0xFF, 0xFF)
# The favicon's 32x32 drawing: a disc at (16, 16), radius 13, and the bolt "M17 6 10 18h5l-1 8 7-12h-5z".
CX, CY, R = 16.0, 16.0, 13.0
BOLT = [(17, 6), (10, 18), (15, 18), (14, 26), (21, 14), (16, 14)]
SS = 4


def inside_bolt(x: float, y: float) -> bool:
    hit = False
    j = len(BOLT) - 1
    for i, (xi, yi) in enumerate(BOLT):
        xj, yj = BOLT[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            hit = not hit
        j = i
    return hit


def draw(size: int) -> bytes:
    """RGBA rows, top to bottom."""
    scale = 32.0 / size
    rows = bytearray()
    for py in range(size):
        rows.append(0)  # PNG filter: none
        for px in range(size):
            disc = bolt = 0
            for sy in range(SS):
                for sx in range(SS):
                    x = (px + (sx + 0.5) / SS) * scale
                    y = (py + (sy + 0.5) / SS) * scale
                    if (x - CX) ** 2 + (y - CY) ** 2 <= R * R:
                        disc += 1
                        if inside_bolt(x, y):
                            bolt += 1
            if not disc:
                rows += b"\0\0\0\0"
                continue
            w = bolt / disc
            rgb = [round(t * (1 - w) + h * w) for t, h in zip(EVERGREEN, WHITE)]
            rows += bytes(rgb) + bytes([round(255 * disc / (SS * SS))])
    return bytes(rows)


def png(size: int) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(draw(size), 9))
            + chunk(b"IEND", b""))


def ico(sizes=SIZES) -> bytes:
    images = [png(s) for s in sizes]
    head = struct.pack("<HHH", 0, 1, len(images))
    offset = len(head) + 16 * len(images)
    entries = b""
    for s, data in zip(sizes, images):
        entries += struct.pack("<BBBBHHII", s % 256, s % 256, 0, 0, 1, 32, len(data), offset)
        offset += len(data)
    return head + entries + b"".join(images)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: make-icon.py OUT.ico")
    with open(sys.argv[1], "wb") as f:
        f.write(ico())
