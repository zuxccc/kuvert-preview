"""Repository-owned procedural envelope icon; standard-library PNG/ICO, no external asset."""

from pathlib import Path
import struct
import zlib


def make(directory):
    size = 256
    rows = []
    for y in range(size):
        row = bytearray()
        for x in range(size):
            color = (37, 115, 182, 255)
            if 40 <= x <= 216 and 65 <= y <= 191:
                edge = x < 47 or x > 209 or y < 72 or y > 184
                flap = abs(y - (75 + min(x - 45, 211 - x) * 0.62)) < 4
                if edge or flap:
                    color = (255, 255, 255, 255)
            row.extend(color)
        rows.append(b"\x00" + row)

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(b"".join(rows)))
        + chunk(b"IEND", b"")
    )
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "icon.png").write_bytes(png)
    (directory / "icon.ico").write_bytes(
        struct.pack("<HHH", 0, 1, 1) + struct.pack("<BBBBHHII", 0, 0, 0, 0, 1, 32, len(png), 22) + png
    )


if __name__ == "__main__":
    make(Path(__file__).resolve().parents[2] / "desktop" / "icons")
