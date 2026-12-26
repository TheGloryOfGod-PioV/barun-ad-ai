"""Inspect bounded image containers without decoding a bitmap on the server."""
import base64
import binascii
from struct import unpack_from, error


def _png(b):
    if b[:16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR":
        return None
    size = unpack_from(">II", b, 16)
    pos, data = 8, False
    for _ in range(4096):
        length = unpack_from(">I", b, pos)[0]
        kind = b[pos + 4:pos + 8]
        end = pos + 8 + length
        crc = unpack_from(">I", b, end)[0]
        if binascii.crc32(b[pos + 4:end]) != crc or kind == b"acTL":
            return None
        if kind == b"IHDR" and pos != 8:
            return None
        if kind == b"IDAT" and length:
            data = True
        pos = end + 4
        if kind == b"IEND":
            return size if data and length == 0 and pos == len(b) else None
    return None


def _jpeg(b):
    if not b.startswith(b"\xff\xd8") or not b.endswith(b"\xff\xd9"):
        return None
    pos, size = 2, None
    for _ in range(2048):
        if b[pos] != 255:
            return None
        pos += 1
        marker = b[pos]
        if marker == 255:
            continue
        length = unpack_from(">H", b, pos + 1)[0]
        if length < 2 or pos + 1 + length > len(b) - 2:
            return None
        if marker in (0xc0, 0xc1, 0xc2):
            if size or length < 8:
                return None
            height, width = unpack_from(">HH", b, pos + 4)
            size = (width, height)
        if marker == 0xda:
            return size if length >= 6 and pos + 1 + length < len(b) - 2 else None
        pos += length + 1
    return None


def _webp(b):
    if b[:4] != b"RIFF" or b[8:12] != b"WEBP" or unpack_from("<I", b, 4)[0] + 8 != len(b):
        return None
    pos, canvas, size = 12, None, None
    for _ in range(1024):
        kind, n = unpack_from("<4sI", b, pos)
        pos += 8
        end = pos + n
        if end > len(b) or kind in (b"ANIM", b"ANMF"):
            return None
        if kind == b"VP8X":
            if pos != 20 or n != 10 or b[pos] & 2:
                return None
            canvas = tuple(1 + int.from_bytes(b[pos+i:pos+i+3], "little") for i in (4,7))
        if kind in (b"VP8 ", b"VP8L"):
            if size is not None:
                return None
            if kind == b"VP8 " and n > 10 and b[pos+3:pos+6] == b"\x9d\x01\x2a":
                size = tuple(v & 16383 for v in unpack_from("<HH", b, pos+6))
            elif kind == b"VP8L" and n > 5 and b[pos] == 47:
                bits = unpack_from("<I", b, pos+1)[0]
                size = (1 + (bits & 16383), 1 + ((bits >> 14) & 16383))
            else:
                return None
        pos = end + (n & 1)
        if pos == len(b):
            return size if canvas is None or size == canvas else None
    return None


def checked(url):
    try:
        prefix, payload = url.split(",", 1)
        fmt = prefix.removeprefix("data:image/").removesuffix(";base64")
        data = base64.b64decode(payload, validate=True)
        size = {"jpeg": _jpeg, "png": _png, "webp": _webp}[fmt](data)
        if not size:
            return False
        width, height = size
        return 0 < width <= 4096 and 0 < height <= 4096 and width * height <= 12_000_000
    except (ValueError, IndexError, KeyError, error, binascii.Error):
        return False
