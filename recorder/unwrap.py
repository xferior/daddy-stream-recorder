"""Unwrap disguised segment payloads back into clean MPEG-TS.

Some edge CDNs serving these streams wrap .ts segments in carrier formats,
presumably to defeat naive CDN hotlinking/scanning:

  - "TIKTIKRAW<ts>"        marker + raw transport stream
  - "TIKTIKTSGZ<gzip(ts)>" marker + gzipped transport stream
  - WebP file whose EXIF chunk contains the TS
  - PNG file with the TS appended after IEND
  - PNG whose decoded pixels contain "TIKTIKPX<u32 size><gzip(ts)>"

`unwrap` probes in cheap-to-expensive order and returns the first plausible
MPEG-TS payload (starts with sync byte 0x47). If nothing matches it returns
the input unchanged, so callers can treat it as pass-through.
"""

from __future__ import annotations

import struct
import zlib
from typing import Optional

TS_SYNC = 0x47
TS_PACKET = 188

_MAGIC_GZ = b"TIKTIKTSGZ"
_MAGIC_RAW = b"TIKTIKRAW"
_MAGIC_PIX = b"TIKTIKPX"

_PNG_SIG = b"\x89PNG\r\n\x1a\n"


def _gunzip(data: bytes) -> bytes:
    return zlib.decompress(data, 16 + zlib.MAX_WBITS)


def _looks_like_ts(data: bytes) -> bool:
    return (
        len(data) > TS_PACKET
        and data[0] == TS_SYNC
        and data[TS_PACKET] == TS_SYNC
    )


def _webp_exif_ts(data: bytes) -> Optional[bytes]:
    if len(data) < 0x10 or data[0:4] != b"RIFF" or data[8:12] != b"WEBP":
        return None
    pos = 0x0C
    while pos + 8 <= len(data):
        ctype = data[pos:pos + 4]
        csize = int.from_bytes(data[pos + 4:pos + 8], "little")
        if csize < 0 or pos + 8 + csize > len(data):
            return None
        if ctype == b"EXIF":
            payload = data[pos + 8:pos + 8 + csize]
            return payload if _looks_like_ts(payload) else None
        # RIFF chunks are word-aligned; odd sizes carry a pad byte.
        pos += 8 + csize + (csize & 1)
    return None


def _png_trailing_ts(data: bytes) -> Optional[bytes]:
    """TS bytes appended after the PNG IEND chunk."""
    if not data.startswith(_PNG_SIG):
        return None
    pos = 8
    while pos + 8 <= len(data):
        clen = int.from_bytes(data[pos:pos + 4], "big")
        if clen > len(data) - pos - 12:
            return None
        ctype = data[pos + 4:pos + 8]
        if ctype == b"IEND":
            tail = data[pos + 8 + clen + 4:]
            return tail if _looks_like_ts(tail) else None
        pos += 12 + clen
    return None


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    return b if pb <= pc else c


def _png_rgb(data: bytes) -> Optional[bytes]:
    """Decode a non-interlaced 8-bit RGB/RGBA PNG to packed RGB bytes."""
    if not data.startswith(_PNG_SIG):
        return None

    width = height = 0
    colour_type = interlace = 0
    idat = bytearray()
    pos = 8
    while pos + 8 <= len(data):
        clen = int.from_bytes(data[pos:pos + 4], "big")
        if clen > len(data) - pos - 12:
            return None
        ctype = data[pos + 4:pos + 8]
        if ctype == b"IHDR":
            ihdr = data[pos + 8:pos + 8 + clen]
            width = int.from_bytes(ihdr[0:4], "big")
            height = int.from_bytes(ihdr[4:8], "big")
            bit_depth, colour_type, _comp, _filt, interlace = ihdr[8:13]
            if bit_depth != 8 or interlace or colour_type not in (2, 6):
                return None
        elif ctype == b"IDAT":
            idat += data[pos + 8:pos + 8 + clen]
        elif ctype == b"IEND":
            break
        pos += 12 + clen

    if not width or not height or not idat:
        return None

    raw = zlib.decompress(bytes(idat))
    bpp = 4 if colour_type == 6 else 3
    stride = width * bpp
    prev = bytes(stride)
    out = bytearray()
    off = 0

    for _ in range(height):
        if off + 1 + stride > len(raw):
            return None
        ftype = raw[off]
        line = raw[off + 1:off + 1 + stride]
        off += 1 + stride

        if ftype == 0:
            cur = line
        elif ftype in (1, 2, 3, 4):
            cur = bytearray(stride)
            for i in range(stride):
                left = cur[i - bpp] if i >= bpp else 0
                up = prev[i]
                upleft = prev[i - bpp] if i >= bpp else 0
                x = line[i]
                if ftype == 1:
                    x += left
                elif ftype == 2:
                    x += up
                elif ftype == 3:
                    x += (left + up) >> 1
                else:
                    x += _paeth(left, up, upleft)
                cur[i] = x & 0xFF
        else:
            return None

        if bpp == 3:
            out += cur
        else:  # drop alpha
            for i in range(0, stride, 4):
                out += cur[i:i + 3]
        prev = bytes(cur)

    return bytes(out)


def _png_pixel_ts(data: bytes) -> Optional[bytes]:
    rgb = _png_rgb(data)
    if rgb is None:
        return None
    idx = rgb.find(_MAGIC_PIX)
    if idx < 0 or idx + 12 > len(rgb):
        return None
    size = int.from_bytes(rgb[idx + 8:idx + 12], "big")
    blob = rgb[idx + 12:idx + 12 + size]
    if size <= 0 or len(blob) != size or blob[:2] != b"\x1f\x8b":
        return None
    out = _gunzip(blob)
    return out if _looks_like_ts(out) else None


def unwrap(data: bytes) -> bytes:
    """Return clean MPEG-TS bytes, or the input if no wrapper is detected."""
    if _looks_like_ts(data):
        return data

    hit = _webp_exif_ts(data)
    if hit:
        return hit

    hit = _png_trailing_ts(data)
    if hit:
        return hit

    if data.startswith(_PNG_SIG):
        try:
            hit = _png_pixel_ts(data)
        except zlib.error:
            hit = None
        if hit:
            return hit
        # It's a PNG but no payload found anywhere -> not a segment.
        raise ValueError("PNG payload without embedded TS")

    idx = data.find(_MAGIC_RAW)
    if idx >= 0 and _looks_like_ts(data[idx + len(_MAGIC_RAW):]):
        return data[idx + len(_MAGIC_RAW):]

    idx = data.find(_MAGIC_GZ)
    if idx >= 0:
        try:
            out = _gunzip(data[idx + len(_MAGIC_GZ):])
            if _looks_like_ts(out):
                return out
        except zlib.error:
            pass

    # Last resort: scan for an MPEG-TS sync pattern anywhere in the buffer.
    for i in range(len(data) - TS_PACKET):
        if data[i] == TS_SYNC and data[i + TS_PACKET] == TS_SYNC:
            return data[i:]

    return data


def decrypt_segment_url(line: str, key: bytes, seq: int) -> str:
    """Segment lines in the playlist are AES-CTR sealed and base64url'ed.

    IV is the media sequence number packed as a 128-bit big-endian counter.
    """
    from cryptography.hazmat.primitives.ciphers import (
        Cipher, algorithms, modes,
    )

    sealed = _b64url_bytes(line)
    iv = struct.pack(">QQ", 0, seq & 0xFFFFFFFFFFFFFFFF)
    dec = Cipher(algorithms.AES(key), modes.CTR(iv)).decryptor()
    return (dec.update(sealed) + dec.finalize()).decode("utf-8")


def _b64url_bytes(s: str) -> bytes:
    import base64

    s = s.replace("-", "+").replace("_", "/")
    s += "=" * (-len(s) % 4)
    return base64.b64decode(s)
