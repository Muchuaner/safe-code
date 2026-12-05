"""SafeCode CUA proxy core (VPS side) + local-helper protocol.

Testable core: permission gating (opt-in + per-session grant + kill switch),
screenshot metadata stripping, bounded timeout and rate limit.
Actual GUI injection lives in the local helper (real-machine, unverified).
"""
import struct
import time

ALLOWED_TOOLS = ('screenshot', 'click', 'type', 'scroll')
CALL_TIMEOUT = 30
RATE_LIMIT_PER_MIN = 60


def strip_png_metadata(data):
    """Keep PNG image, transparency and animation chunks, or return empty bytes."""
    signature = b'\x89PNG\r\n\x1a\n'
    if not data.startswith(signature):
        return b''
    out = bytearray(signature)
    i = len(signature)
    keep = {b'IHDR', b'PLTE', b'IDAT', b'IEND', b'tRNS', b'acTL', b'fcTL', b'fdAT'}
    seen_image_data = False
    while i + 12 <= len(data):
        length = struct.unpack_from('>I', data, i)[0]
        ctype = data[i + 4:i + 8]
        end = i + 12 + length
        if end > len(data) or not ctype.isalpha() or (ctype == b'IHDR') != (i == len(signature)):
            return b''
        if ctype == b'IDAT':
            seen_image_data = True
        if ctype in keep:
            out += data[i:end]
        elif ctype[:1].isupper():
            return b''  # Unknown critical chunk.
        if ctype == b'IEND':
            return bytes(out) if length == 0 and seen_image_data else b''
        i = end
    return b''


def strip_jpeg_exif(data):
    """Strip JPEG metadata before and between scans, or return empty bytes."""
    if not data.startswith(b'\xff\xd8'):
        return b''
    out = bytearray(data[:2])
    i = 2
    scanning = False
    while i < len(data):
        start = i
        if scanning:
            start = data.find(b'\xff', i)
            if start == -1:
                # Accept EOF in entropy data for callers that omit EOI.
                out += data[i:]
                return bytes(out)
            out += data[i:start]
        elif data[start] != 0xFF:
            return b''
        code = start + 1
        while code < len(data) and data[code] == 0xFF:
            code += 1
        if code == len(data):
            return b''
        marker = data[code]
        i = code + 1
        if marker == 0xD9:
            out += data[start:i]
            return bytes(out)
        if marker == 0x01 or (scanning and (marker == 0x00 or 0xD0 <= marker <= 0xD7)):
            out += data[start:i]
            continue
        if marker < 0xC0 or 0xD0 <= marker <= 0xD8 or i + 2 > len(data):
            return b''
        length = struct.unpack_from('>H', data, i)[0]
        end = i + length
        if length < 2 or end > len(data):
            return b''
        # The fixed Adobe APP14 segment tells decoders how to interpret color.
        adobe_color = (marker == 0xEE and length == 14
                       and data[i + 2:i + 7] == b'Adobe' and data[end - 1] <= 2)
        if adobe_color or not (0xE0 <= marker <= 0xEF or marker == 0xFE):
            out += data[start:end]
        scanning = marker == 0xDA
        i = end
    return b''


class CuaGate:
    def __init__(self, enabled=False, granted=False, killed=False):
        self.enabled = enabled
        self.granted = granted
        self.killed = killed
        self._calls = []

    def check(self, tool, now=None):
        now = time.monotonic() if now is None else now
        if not self.enabled or self.killed or not self.granted:
            return 'denied'
        if tool not in ALLOWED_TOOLS:
            return 'unknown_tool'
        self._calls = [t for t in self._calls if now - t < 60]
        if len(self._calls) >= RATE_LIMIT_PER_MIN:
            return 'rate_limited'
        self._calls.append(now)
        return 'ok'
