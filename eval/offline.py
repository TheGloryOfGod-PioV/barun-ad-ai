"""Local test client and deterministic image fixtures. No live credentials."""
import base64
import struct
import zlib
from fastapi.testclient import TestClient as FastAPIClient

ORIGIN = "http://127.0.0.1:8765"


def TestClient(app, **options):
    options.setdefault("base_url", ORIGIN)
    options.setdefault("client", ("127.0.0.1", 50001))
    options.setdefault("headers", {"Origin": ORIGIN})
    return FastAPIClient(app, **options)


def png(size=None, width=1, height=1):
    def chunk(kind, payload):
        return struct.pack(">I",len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload))
    file = bytes.fromhex("89504e470d0a1a0a")
    file += chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0))
    file += chunk(b"IDAT", zlib.compress(bytes(2)))
    if size:
        file += chunk(b"teSt", bytes(size - len(file) - 24))
    return base64.b64encode(file + chunk(b"IEND",b"")).decode("ascii")


def offline_settings(settings, **kwargs):
    from contextlib import ExitStack
    from unittest.mock import patch
    from app import privacy
    stack = ExitStack()
    stack.enter_context(patch.multiple(privacy, _units=0, _calls=0))
    for k, v in kwargs.items():
        target = settings.tab if k.endswith("_api_key") else settings
        stack.enter_context(patch.object(target, k, v))
    return stack
