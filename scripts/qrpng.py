"""A QR code as a PNG, with nothing but the standard library: what SteamOS ships cannot draw one everywhere.

Byte mode, error correction M, versions 1 to 6 (up to 106 bytes), which is plenty for an address.
"""
from __future__ import annotations

import struct
import zlib

#            version: (error correction bytes per block, [data bytes of each block])
BLOCKS = {1: (10, [16]), 2: (16, [28]), 3: (26, [44]), 4: (18, [32, 32]), 5: (24, [43, 43]), 6: (16, [27, 27, 27, 27])}
EXP, LOG = [1] * 512, [0] * 256
for _i in range(1, 512):
    EXP[_i] = EXP[_i - 1] << 1 ^ (0x11D if EXP[_i - 1] & 128 else 0)
for _i in range(255):
    LOG[EXP[_i]] = _i


def _correction(data: list[int], count: int) -> list[int]:
    generator = [1]
    for i in range(count):
        longer = [0] * (len(generator) + 1)
        for j, g in enumerate(generator):
            longer[j] ^= g
            longer[j + 1] ^= EXP[LOG[g] + i] if g else 0
        generator = longer
    rest = data + [0] * count
    for i in range(len(data)):
        lead = rest[i]
        for j, g in enumerate(generator if lead else []):
            rest[i + j] ^= EXP[LOG[g] + LOG[lead]] if g else 0
    return rest[len(data):]


def _codewords(text: str) -> tuple[int, list[int]]:
    raw = text.encode()
    version = next((v for v, (_, blocks) in BLOCKS.items() if len(raw) + 2 <= sum(blocks)), 0)
    if not version:
        raise ValueError("too long for a QR code of this size")
    count, blocks = BLOCKS[version]
    room = sum(blocks)
    bits = f"0100{len(raw):08b}" + "".join(f"{b:08b}" for b in raw) + "0000"
    bits = bits[:room * 8].ljust((min(len(bits), room * 8) + 7) // 8 * 8, "0")
    data = [int(bits[i:i + 8], 2) for i in range(0, len(bits), 8)]
    data += [(0xEC, 0x11)[i % 2] for i in range(room - len(data))]
    parts, at = [], 0
    for size in blocks:
        parts.append(data[at:at + size])
        at += size
    checks = [_correction(p, count) for p in parts]
    return version, ([p[i] for i in range(max(blocks)) for p in parts if i < len(p)]
                     + [c[i] for i in range(count) for c in checks])


def matrix(text: str) -> list[list[bool]]:
    """True is dark. Without the white border."""
    version, words = _codewords(text)
    size = 17 + 4 * version
    dark: list[list[bool | None]] = [[None] * size for _ in range(size)]

    def square(cx: int, cy: int, rings: int) -> None:
        for y in range(cy - rings, cy + rings + 1):
            for x in range(cx - rings, cx + rings + 1):
                if 0 <= x < size and 0 <= y < size:
                    far = max(abs(x - cx), abs(y - cy))
                    dark[y][x] = far not in ((2, 4) if rings == 4 else (1,))

    for x, y in ((3, 3), (size - 4, 3), (3, size - 4)):
        square(x, y, 4)
    if version > 1:
        square(size - 7, size - 7, 2)
    for i in range(8, size - 8):
        dark[6][i] = dark[i][6] = i % 2 == 0
    # format: level M (00) and mask 0 (000), always the same fifteen bits
    form = 0b101010000010010
    for i in range(15):
        bit = bool(form >> i & 1)
        dark[i if i < 6 else i + 1 if i < 8 else size - 15 + i][8] = bit
        dark[8][size - 1 - i if i < 8 else 15 - i if i < 9 else 14 - i] = bit
    dark[size - 8][8] = True

    stream = iter("".join(f"{w:08b}" for w in words))
    x, up = size - 1, True
    while x > 0:
        x -= x == 6
        for y in (range(size - 1, -1, -1) if up else range(size)):
            for column in (x, x - 1):
                if dark[y][column] is None:
                    dark[y][column] = (next(stream, "0") == "1") != ((column + y) % 2 == 0)
        x, up = x - 2, not up
    return [[bool(cell) for cell in row] for row in dark]


def png(text: str, scale: int = 8, border: int = 4) -> bytes:
    rows = matrix(text)
    size = len(rows) + 2 * border
    line = lambda cells: b"\0" + b"".join((b"\0" if c else b"\xff") * scale for c in cells)  # noqa: E731
    empty = [False] * size
    body = b"".join(line(r) * scale for r in
                    [empty] * border + [[False] * border + r + [False] * border for r in rows] + [empty] * border)

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size * scale, size * scale, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(body, 9)) + chunk(b"IEND", b""))
