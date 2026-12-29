"""Render store screenshots with the app's own 320x170 drawing code.

Usage: python3 packaging/make_screenshots.py registry.json
"""

import struct
import sys
import tempfile
import zlib
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cz_batch_store import config, disk, fbui  # noqa: E402
from cz_batch_store.models import BatchAction, SourceMode  # noqa: E402


def png(path: Path, bgra: bytes, width: int = 320, height: int = 170) -> None:
    rows = bytearray()
    for y in range(height):
        rows.append(0)
        row = bgra[y * width * 4 : (y + 1) * width * 4]
        for x in range(0, len(row), 4):
            rows += bytes((row[x + 2], row[x + 1], row[x]))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    head = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", head) + chunk(b"IDAT", zlib.compress(bytes(rows), 9)) + chunk(b"IEND", b""))


def main(registry: Path) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "registry_global.json").write_bytes(registry.read_bytes())
        card = (29 * 1024**3, 21 * 1024**3)  # a 32 GB card, not this machine's disk
        with mock.patch.object(config, "CACHE_DIR", Path(tmp)), \
                mock.patch.object(config, "PENDING_JOURNAL_PATH", Path(tmp) / "pending.json"), \
                mock.patch.object(disk, "get_disk_usage", return_value=card), \
                mock.patch.object(disk, "probe_apt_disk_delta", return_value=None), \
                mock.patch("cz_batch_store.dpkg_state.get_installed_packages", return_value={}):
            app = fbui.FramebufferStoreApp(source_mode=SourceMode.REGISTRY_GLOBAL)
            for package in app.packages[:3]:
                app.selections[package.name] = BatchAction.INSTALL
            app.cursor = 1
            png(ROOT / "screenshots" / "list.png", app.render().to_bgra32())
            app.handle_key("x")
            png(ROOT / "screenshots" / "confirm.png", app.render().to_bgra32())


if __name__ == "__main__":
    main(Path(sys.argv[1]))
