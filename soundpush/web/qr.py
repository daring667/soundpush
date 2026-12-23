"""Small dependency-free QR Code (byte mode, ECC level L) SVG renderer.

Connection pages show a local QR for device verification URLs. Keeping the
encoder in-process guarantees the URL never travels to an external QR service.
Versions 1-10 cover ~270 bytes, far more than any provider device URL.
"""

from __future__ import annotations

# version: (total codewords, data codewords, ec codewords per block, block groups, alignment)
# block groups: tuple of (count, data_bytes_per_block)
_TABLES = {
    1: (26, 19, 7, ((1, 19),), ()),
    2: (44, 34, 10, ((1, 34),), (6, 18)),
    3: (70, 55, 15, ((1, 55),), (6, 22)),
    4: (100, 80, 20, ((1, 80),), (6, 26)),
    5: (134, 108, 26, ((1, 108),), (6, 30)),
    6: (172, 136, 18, ((2, 68),), (6, 34)),
    7: (196, 156, 20, ((2, 78),), (6, 22, 38)),
    8: (242, 194, 24, ((2, 97),), (6, 24, 42)),
    9: (292, 232, 30, ((2, 116),), (6, 26, 46)),
    10: (346, 274, 18, ((2, 68), (2, 69)), (6, 28, 50)),
}

# GF(256) with primitive polynomial x^8 + x^4 + x^3 + x^2 + 1 (0x11D).
_GF_EXP = [0] * 512
_GF_LOG = [0] * 256


def _init_gf():
    value = 1
    for i in range(255):
        _GF_EXP[i] = value
        _GF_LOG[value] = i
        value <<= 1
        if value & 0x100:
            value ^= 0x11D
    for i in range(255, 512):
        _GF_EXP[i] = _GF_EXP[i - 255]


_init_gf()


def _gf_mul(a, b):
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator(degree):
    poly = [1]
    for i in range(degree):
        nxt = [0] * (len(poly) + 1)
        factor = _GF_EXP[i]
        for j, coefficient in enumerate(poly):
            nxt[j] ^= coefficient
            nxt[j + 1] ^= _gf_mul(coefficient, factor)
        poly = nxt
    return poly


def _rs_remainder(data, degree):
    generator = _rs_generator(degree)
    remainder = [0] * degree
    for byte in data:
        factor = byte ^ remainder[0]
        remainder = remainder[1:] + [0]
        for i in range(degree):
            remainder[i] ^= _gf_mul(generator[i + 1], factor)
    return remainder


def _encode_data(content: bytes, version: int) -> list[int]:
    _, capacity, _, _, _ = _TABLES[version]
    bits = []

    def push(value, count):
        for i in range(count - 1, -1, -1):
            bits.append((value >> i) & 1)

    push(0b0100, 4)
    push(len(content), 16 if version >= 10 else 8)
    for byte in content:
        push(byte, 8)
    # Terminator, byte alignment and alternating pad codewords.
    remaining = capacity * 8 - len(bits)
    push(0, min(4, remaining))
    while len(bits) % 8:
        bits.append(0)
    data = []
    for i in range(0, len(bits), 8):
        byte = 0
        for bit in bits[i:i + 8]:
            byte = (byte << 1) | bit
        data.append(byte)
    pads = (0xEC, 0x11)
    index = 0
    while len(data) < capacity:
        data.append(pads[index % 2])
        index += 1
    return data


def _interleave(content: bytes, version: int) -> list[int]:
    _, _, ec_len, groups, _ = _TABLES[version]
    data = _encode_data(content, version)
    blocks = []
    offset = 0
    for count, size in groups:
        for _ in range(count):
            block = data[offset:offset + size]
            offset += size
            blocks.append((block, _rs_remainder(block, ec_len)))
    codewords = []
    max_data = max(len(block[0]) for block in blocks)
    for i in range(max_data):
        for block, _ in blocks:
            if i < len(block):
                codewords.append(block[i])
    for i in range(ec_len):
        for _, ec in blocks:
            codewords.append(ec[i])
    return codewords


class _Matrix:
    def __init__(self, version: int):
        self.version = version
        self.size = 4 * version + 17
        self.modules = [[False] * self.size for _ in range(self.size)]
        self.function = [[False] * self.size for _ in range(self.size)]

    def set_function(self, x, y, dark):
        if 0 <= x < self.size and 0 <= y < self.size:
            self.modules[y][x] = bool(dark)
            self.function[y][x] = True

    def draw_finder(self, x, y):
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                dist = max(abs(dx), abs(dy))
                self.set_function(x + dx, y + dy, dist not in (2, 4))

    def draw_alignment(self, x, y):
        for dy in range(-2, 3):
            for dx in range(-2, 3):
                dist = max(abs(dx), abs(dy))
                self.set_function(x + dx, y + dy, dist != 1)

    def draw_format(self, mask):
        # ECC level L has format bits 01.
        data = (0b01 << 3) | mask
        rem = data
        for _ in range(10):
            rem = (rem << 1) ^ ((rem >> 9) * 0x537)
        bits = (data << 10 | rem) ^ 0x5412
        size = self.size

        # Standard placement (Nayuki): first copy around top-left finder.
        for i in range(6):
            self.set_function(8, i, (bits >> i) & 1)
        self.set_function(8, 7, (bits >> 6) & 1)
        self.set_function(8, 8, (bits >> 7) & 1)
        self.set_function(7, 8, (bits >> 8) & 1)
        for i in range(9, 15):
            self.set_function(14 - i, 8, (bits >> i) & 1)
        for i in range(8):
            self.set_function(size - 1 - i, 8, (bits >> i) & 1)
        for i in range(8, 15):
            self.set_function(8, size - 15 + i, (bits >> i) & 1)
        self.set_function(8, size - 8, True)

    def draw_version(self):
        if self.version < 7:
            return
        rem = self.version
        for _ in range(12):
            rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
        bits = self.version << 12 | rem
        for i in range(18):
            bit = (bits >> i) & 1
            a = self.size - 11 + i % 3
            b = i // 3
            self.set_function(a, b, bit)
            self.set_function(b, a, bit)

    def draw_function_patterns(self):
        size = self.size
        for i in range(size):
            self.set_function(6, i, i % 2 == 0)
            self.set_function(i, 6, i % 2 == 0)
        self.draw_finder(3, 3)
        self.draw_finder(size - 4, 3)
        self.draw_finder(3, size - 4)
        positions = _TABLES[self.version][4]
        if positions:
            first, last = positions[0], positions[-1]
            corners = {(first, first), (first, last), (last, first)}
            for y in positions:
                for x in positions:
                    if (x, y) not in corners:
                        self.draw_alignment(x, y)
        # Reserve format areas before data placement; final bits written later.
        self.draw_format(0)
        self.draw_version()

    def draw_codewords(self, codewords, mask):
        size = self.size
        bits = []
        for byte in codewords:
            for i in range(7, -1, -1):
                bits.append((byte >> i) & 1)
        index = 0
        right = size - 1
        while right >= 1:
            if right == 6:
                right = 5
            for vert in range(size):
                for j in range(2):
                    x = right - j
                    upward = ((right + 1) & 2) == 0
                    y = size - 1 - vert if upward else vert
                    if not self.function[y][x]:
                        dark = bool(bits[index]) if index < len(bits) else False
                        if mask == 0 and (x + y) % 2 == 0:
                            dark = not dark
                        self.modules[y][x] = dark
                        index += 1
            right -= 2


def _choose_version(length: int) -> int:
    for version in sorted(_TABLES):
        _, data_capacity, _, _, _ = _TABLES[version]
        count_bits = 16 if version >= 10 else 8
        if 4 + count_bits + 8 * length <= data_capacity * 8:
            return version
    raise ValueError("QR payload is too long")


def qr_matrix(content: str) -> list[list[bool]]:
    raw = content.encode("utf-8")
    version = _choose_version(len(raw))
    matrix = _Matrix(version)
    matrix.draw_function_patterns()
    matrix.draw_codewords(_interleave(raw, version), 0)
    matrix.draw_format(0)
    return matrix.modules


def qr_svg(content: str, *, scale: int = 8, border: int = 4) -> str:
    """Render ``content`` as an inline SVG string (no external requests)."""
    matrix = qr_matrix(content)
    size = len(matrix)
    total = size + border * 2
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {total} {total}" '
        f'width="{total * scale}" height="{total * scale}" role="img" '
        'aria-label="QR code" shape-rendering="crispEdges">',
        f'<rect width="{total}" height="{total}" fill="#ffffff"/>',
        '<path fill="#111111" d="',
    ]
    for y, row in enumerate(matrix):
        x = 0
        while x < size:
            if not row[x]:
                x += 1
                continue
            start = x
            while x < size and row[x]:
                x += 1
            width = x - start
            parts.append(f"M{start + border} {y + border}h{width}v1h-{width}z")
    parts.append('"/></svg>')
    return "".join(parts)
