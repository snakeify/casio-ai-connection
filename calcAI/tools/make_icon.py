"""Draw the 30x19 monochrome menu icon of the CalcIA add-in (no PIL needed)."""
import struct, sys, zlib

W, H = 30, 19
px = [[0] * W for _ in range(H)]   # 1 = black

def put(x, y):
    if 0 <= x < W and 0 <= y < H:
        px[y][x] = 1

# Speech bubble
for x in range(2, 26):
    put(x, 0); put(x, 13)
for y in range(1, 13):
    put(1, y); put(26, y)
for x, y in [(4, 14), (5, 14), (4, 15), (3, 16), (6, 14)]:
    put(x, y)

# "IA" in a 3x5 font scaled x2
glyphs = {
    "I": ["###", ".#.", ".#.", ".#.", "###"],
    "A": [".#.", "#.#", "###", "#.#", "#.#"],
}
def letter(ch, ox, oy):
    for j, row in enumerate(glyphs[ch]):
        for i, c in enumerate(row):
            if c == "#":
                for dx in (0, 1):
                    for dy in (0, 1):
                        put(ox + 2 * i + dx, oy + 2 * j + dy)
letter("I", 6, 2)
letter("A", 15, 2)

# USB cable going out of the bubble to the right
for x in range(26, 30):
    put(x, 7)
for y in range(5, 10):
    put(29, y)

raw = b"".join(b"\x00" + bytes(0 if p else 255 for p in row) for row in px)
def chunk(tag, data):
    c = tag + data
    return struct.pack(">I", len(data)) + c + struct.pack(">I", zlib.crc32(c) & 0xffffffff)
png = (b"\x89PNG\r\n\x1a\n"
       + chunk(b"IHDR", struct.pack(">IIBBBBB", W, H, 8, 0, 0, 0, 0))
       + chunk(b"IDAT", zlib.compress(raw))
       + chunk(b"IEND", b""))
open(sys.argv[1], "wb").write(png)
for row in px:
    print("".join("#" if p else "." for p in row))
