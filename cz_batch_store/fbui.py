# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Konstantinos Kourtis
"""Native 320x170 direct-framebuffer (/dev/fb_lcd) + evdev frontend for Cardputer Zero (v2.1.0).

Zero external dependencies (Python 3 stdlib only):
- 5x8 bitmap font with true 1px descenders (g, j, p, q, y)
- Live search (/ or l), App Detail screen (Enter), scrollable Confirm & Summary lists
- Background worker thread for live Esc cancellation + APT::Status-Fd progress bar
- On-screen sudo password modal (sudo -S -v) when launched from APPLaunch without passwordless sudo
- Smart evdev keyboard discovery via /sys/class/input + Shift modifier tracking
- Dynamic framebuffer geometry via FBIOGET_VSCREENINFO / FBIOGET_FSCREENINFO ioctl
"""

from __future__ import annotations

import fcntl
import mmap
import os
import select
import struct
import textwrap
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import __version__
from .config import (
    APP_TITLE,
    DEFAULT_EXPORT_PATH,
    LEGACY_EXPORT_PATH,
    DEFAULT_FB_DEVICES,
    DEFAULT_KBD_DEVICES,
    FB_HEIGHT,
    FB_WIDTH,
    MIN_FREE_BYTES_AFTER_INSTALL,
    authenticate_sudo_password,
    has_passwordless_sudo,
    is_root,
)
from .disk import estimate_batch_disk_check, format_bytes
from .dpkg_state import annotate_package_states
from .models import BatchAction, PackageState, ProgressUpdate, SourceMode, StorePackage, TransactionSummary
from .profiles import export_installed_store_apps, plan_import_selections
from .fbrepos import MODES as REPO_MODES, RepoScreens
from .journal import reconcile_pending_journal
from .registry import annotate_share_codes, load_cached_registry, resolve_share_codes, sync_registry, sync_share_codes
from .repo import load_demo_packages, load_store_packages, sync_store_repo
from .runner import crashed_summary, execute_batch

# Compact 5x8 ASCII bitmap font (32..126) with clean 1px descenders for g, j, p, q, y, ',', ';'
_FONT_5X8: Dict[str, Tuple[int, ...]] = {
    " ": (0, 0, 0, 0, 0, 0, 0, 0),
    "!": (4, 4, 4, 4, 4, 0, 4, 0),
    '"': (10, 10, 0, 0, 0, 0, 0, 0),
    "#": (10, 31, 10, 10, 31, 10, 0, 0),
    "$": (4, 15, 20, 14, 5, 30, 4, 0),
    "%": (24, 25, 2, 4, 8, 19, 3, 0),
    "&": (12, 18, 20, 8, 21, 18, 13, 0),
    "'": (4, 4, 0, 0, 0, 0, 0, 0),
    "(": (2, 4, 8, 8, 8, 4, 2, 0),
    ")": (8, 4, 2, 2, 2, 4, 8, 0),
    "*": (0, 4, 21, 14, 21, 4, 0, 0),
    "+": (0, 4, 4, 31, 4, 4, 0, 0),
    ",": (0, 0, 0, 0, 0, 4, 4, 8),
    "-": (0, 0, 0, 31, 0, 0, 0, 0),
    ".": (0, 0, 0, 0, 0, 6, 6, 0),
    "/": (1, 1, 2, 4, 8, 16, 16, 0),
    "0": (14, 17, 19, 21, 25, 17, 14, 0),
    "1": (4, 12, 4, 4, 4, 4, 14, 0),
    "2": (14, 17, 1, 6, 8, 16, 31, 0),
    "3": (30, 1, 1, 14, 1, 1, 30, 0),
    "4": (2, 6, 10, 18, 31, 2, 2, 0),
    "5": (31, 16, 30, 1, 1, 17, 14, 0),
    "6": (14, 16, 30, 17, 17, 17, 14, 0),
    "7": (31, 1, 2, 4, 8, 8, 8, 0),
    "8": (14, 17, 17, 14, 17, 17, 14, 0),
    "9": (14, 17, 17, 15, 1, 2, 12, 0),
    ":": (0, 6, 6, 0, 6, 6, 0, 0),
    ";": (0, 6, 6, 0, 6, 4, 4, 8),
    "<": (2, 4, 8, 16, 8, 4, 2, 0),
    "=": (0, 0, 31, 0, 31, 0, 0, 0),
    ">": (8, 4, 2, 1, 2, 4, 8, 0),
    "?": (14, 17, 1, 6, 4, 0, 4, 0),
    "@": (14, 17, 23, 21, 23, 16, 14, 0),
    "A": (14, 17, 17, 31, 17, 17, 17, 0),
    "B": (30, 17, 17, 30, 17, 17, 30, 0),
    "C": (14, 17, 16, 16, 16, 17, 14, 0),
    "D": (28, 18, 17, 17, 17, 18, 28, 0),
    "E": (31, 16, 16, 30, 16, 16, 31, 0),
    "F": (31, 16, 16, 30, 16, 16, 16, 0),
    "G": (14, 17, 16, 23, 17, 17, 15, 0),
    "H": (17, 17, 17, 31, 17, 17, 17, 0),
    "I": (14, 4, 4, 4, 4, 4, 14, 0),
    "J": (7, 2, 2, 2, 18, 18, 12, 0),
    "K": (17, 18, 20, 24, 20, 18, 17, 0),
    "L": (16, 16, 16, 16, 16, 16, 31, 0),
    "M": (17, 27, 21, 21, 17, 17, 17, 0),
    "N": (17, 25, 21, 19, 17, 17, 17, 0),
    "O": (14, 17, 17, 17, 17, 17, 14, 0),
    "P": (30, 17, 17, 30, 16, 16, 16, 0),
    "Q": (14, 17, 17, 17, 21, 18, 13, 0),
    "R": (30, 17, 17, 30, 20, 18, 17, 0),
    "S": (15, 16, 16, 14, 1, 1, 30, 0),
    "T": (31, 4, 4, 4, 4, 4, 4, 0),
    "U": (17, 17, 17, 17, 17, 17, 14, 0),
    "V": (17, 17, 17, 17, 17, 10, 4, 0),
    "W": (17, 17, 17, 21, 21, 27, 17, 0),
    "X": (17, 17, 10, 4, 10, 17, 17, 0),
    "Y": (17, 17, 10, 4, 4, 4, 4, 0),
    "Z": (31, 1, 2, 4, 8, 16, 31, 0),
    "[": (14, 8, 8, 8, 8, 8, 14, 0),
    "\\": (16, 16, 8, 4, 2, 1, 1, 0),
    "]": (14, 2, 2, 2, 2, 2, 14, 0),
    "^": (4, 10, 17, 0, 0, 0, 0, 0),
    "_": (0, 0, 0, 0, 0, 0, 0, 31),
    "`": (8, 4, 0, 0, 0, 0, 0, 0),
    "a": (0, 0, 14, 1, 15, 17, 15, 0),
    "b": (16, 16, 30, 17, 17, 17, 30, 0),
    "c": (0, 0, 14, 17, 16, 17, 14, 0),
    "d": (1, 1, 15, 17, 17, 17, 15, 0),
    "e": (0, 0, 14, 17, 31, 16, 14, 0),
    "f": (6, 8, 28, 8, 8, 8, 8, 0),
    "g": (0, 0, 15, 17, 17, 15, 1, 14),
    "h": (16, 16, 30, 17, 17, 17, 17, 0),
    "i": (4, 0, 12, 4, 4, 4, 14, 0),
    "j": (2, 0, 6, 2, 2, 2, 18, 12),
    "k": (16, 16, 18, 20, 24, 20, 18, 0),
    "l": (12, 4, 4, 4, 4, 4, 14, 0),
    "m": (0, 0, 26, 21, 21, 21, 17, 0),
    "n": (0, 0, 30, 17, 17, 17, 17, 0),
    "o": (0, 0, 14, 17, 17, 17, 14, 0),
    "p": (0, 0, 30, 17, 17, 30, 16, 16),
    "q": (0, 0, 15, 17, 17, 15, 1, 1),
    "r": (0, 0, 22, 25, 16, 16, 16, 0),
    "s": (0, 0, 15, 16, 14, 1, 30, 0),
    "t": (8, 8, 28, 8, 8, 9, 6, 0),
    "u": (0, 0, 17, 17, 17, 19, 13, 0),
    "v": (0, 0, 17, 17, 17, 10, 4, 0),
    "w": (0, 0, 17, 17, 21, 21, 10, 0),
    "x": (0, 0, 17, 10, 4, 10, 17, 0),
    "y": (0, 0, 17, 17, 17, 15, 1, 14),
    "z": (0, 0, 31, 2, 4, 8, 31, 0),
    "{": (6, 8, 8, 16, 8, 8, 6, 0),
    "|": (4, 4, 4, 4, 4, 4, 4, 0),
    "}": (12, 2, 2, 1, 2, 2, 12, 0),
    "~": (0, 0, 8, 21, 2, 0, 0, 0),
}

COL_BG = (15, 23, 34)
COL_HEADER = (20, 184, 166)
COL_HEADER_WARN = (234, 179, 8)
COL_HEADER_TEXT = (9, 14, 22)
COL_BAR = (26, 38, 54)
COL_ROW_SEL = (38, 66, 98)
COL_TEXT = (236, 242, 248)
COL_DIM = (142, 160, 180)
COL_GREEN = (52, 211, 153)
COL_YELLOW = (251, 191, 36)
COL_RED = (248, 113, 113)
COL_CYAN = (56, 189, 248)
COL_BORDER = (51, 72, 96)

KEY_LEFTSHIFT = 42
KEY_RIGHTSHIFT = 54

_EVDEV_KEYMAP: Dict[int, str] = {
    1: "ESC", 14: "BACKSPACE", 15: "TAB", 28: "ENTER", 57: "SPACE",
    103: "UP", 108: "DOWN", 105: "LEFT", 106: "RIGHT", 104: "PGUP", 109: "PGDN",
    16: "q", 17: "w", 18: "e", 19: "r", 20: "t", 21: "y", 22: "u", 23: "i", 24: "o", 25: "p",
    30: "a", 31: "s", 32: "d", 33: "f", 34: "g", 35: "h", 36: "j", 37: "k", 38: "l",
    44: "z", 45: "x", 46: "c", 47: "v", 48: "b", 49: "n", 50: "m",
    53: "/", 12: "-", 13: "=", 26: "[", 27: "]", 39: ";", 40: "'", 51: ",", 52: ".",
    2: "1", 3: "2", 4: "3", 5: "4", 6: "5", 7: "6", 8: "7", 9: "8", 10: "9", 11: "0",
}

_SHIFT_MAP: Dict[str, str] = {
    "1": "!", "2": "@", "3": "#", "4": "$", "5": "%", "6": "^", "7": "&", "8": "*", "9": "(", "0": ")",
    "-": "_", "=": "+", "[": "{", "]": "}", ";": ":", "'": '"', ",": "<", ".": ">", "/": "?",
}

FILTERS = ("ALL", "AVAIL", "UPG", "INST", "QUEUE")
SOURCES = (SourceMode.APT, SourceMode.REGISTRY_GLOBAL, SourceMode.REGISTRY_CN)

# Linux fbdev ioctl constants
FBIOGET_VSCREENINFO = 0x4600
FBIOGET_FSCREENINFO = 0x4602


@dataclass
class FramebufferInfo:
    width: int = FB_WIDTH
    height: int = FB_HEIGHT
    bpp: int = 16
    line_length: int = FB_WIDTH * 2
    bgr: bool = False


def probe_fb_info(fb_fd: int, fb_path: str) -> FramebufferInfo:
    """Read real screen geometry, stride, and channel order via Linux fbdev ioctls."""
    info = FramebufferInfo()
    try:
        vinfo = bytearray(160)
        fcntl.ioctl(fb_fd, FBIOGET_VSCREENINFO, vinfo)
        xres, yres = struct.unpack_from("II", vinfo, 0)
        bpp = struct.unpack_from("I", vinfo, 24)[0]
        red_offset = struct.unpack_from("I", vinfo, 32)[0]
        blue_offset = struct.unpack_from("I", vinfo, 56)[0]
        if xres > 0 and yres > 0:
            info.width = xres
            info.height = yres
        if bpp in (16, 32):
            info.bpp = bpp
        info.bgr = blue_offset > red_offset
    except OSError:
        name = os.path.basename(fb_path)
        bpp_file = Path(f"/sys/class/graphics/{name}/bits_per_pixel")
        if bpp_file.is_file():
            try:
                info.bpp = int(bpp_file.read_text().strip())
            except (OSError, ValueError):
                pass

    try:
        finfo = bytearray(68)
        fcntl.ioctl(fb_fd, FBIOGET_FSCREENINFO, finfo)
        line_len = struct.unpack_from("I", finfo, 48)[0]
        if line_len >= info.width * (info.bpp // 8):
            info.line_length = line_len
        else:
            info.line_length = info.width * (info.bpp // 8)
    except OSError:
        info.line_length = info.width * (info.bpp // 8)
    return info


class Canvas320x170:
    """In-memory 320x170 RGB888 canvas with RGB565/BGR565/BGRA32 + stride export."""

    def __init__(self, width: int = FB_WIDTH, height: int = FB_HEIGHT) -> None:
        self.width = width
        self.height = height
        self.buf = bytearray(width * height * 3)

    def clear(self, color: Tuple[int, int, int] = COL_BG) -> None:
        self.buf[:] = bytes(color) * (self.width * self.height)

    def fill_rect(self, x: int, y: int, w: int, h: int, color: Tuple[int, int, int]) -> None:
        x0 = max(0, x)
        y0 = max(0, y)
        x1 = min(self.width, x + w)
        y1 = min(self.height, y + h)
        if x0 >= x1 or y0 >= y1:
            return
        row_bytes = bytes(color) * (x1 - x0)
        stride = self.width * 3
        for yy in range(y0, y1):
            start = yy * stride + x0 * 3
            self.buf[start : start + len(row_bytes)] = row_bytes

    def draw_text(self, x: int, y: int, text: str, color: Tuple[int, int, int], max_chars: Optional[int] = None) -> None:
        if max_chars is not None and len(text) > max_chars:
            text = text[: max(0, max_chars - 1)] + "~" if max_chars > 1 else text[:max_chars]
        r, g, b = color
        stride = self.width * 3
        cx = x
        for ch in text:
            if cx + 5 > self.width:
                break
            glyph = _FONT_5X8.get(ch, _FONT_5X8["?"])
            for row_i, mask in enumerate(glyph):
                py = y + row_i
                if py < 0 or py >= self.height:
                    continue
                row_off = py * stride
                for col_i in range(5):
                    if mask & (16 >> col_i):
                        px = cx + col_i
                        if 0 <= px < self.width:
                            idx = row_off + px * 3
                            self.buf[idx] = r
                            self.buf[idx + 1] = g
                            self.buf[idx + 2] = b
            cx += 6

    def to_rgb565(self, *, bgr: bool = False) -> bytes:
        out = bytearray(self.width * self.height * 2)
        b = self.buf
        j = 0
        if bgr:
            for i in range(0, len(b), 3):
                val = ((b[i + 2] & 0xF8) << 8) | ((b[i + 1] & 0xFC) << 3) | (b[i] >> 3)
                out[j] = val & 0xFF
                out[j + 1] = (val >> 8) & 0xFF
                j += 2
        else:
            for i in range(0, len(b), 3):
                val = ((b[i] & 0xF8) << 8) | ((b[i + 1] & 0xFC) << 3) | (b[i + 2] >> 3)
                out[j] = val & 0xFF
                out[j + 1] = (val >> 8) & 0xFF
                j += 2
        return bytes(out)

    def to_bgra32(self) -> bytes:
        out = bytearray(self.width * self.height * 4)
        b = self.buf
        j = 0
        for i in range(0, len(b), 3):
            out[j] = b[i + 2]
            out[j + 1] = b[i + 1]
            out[j + 2] = b[i]
            out[j + 3] = 255
            j += 4
        return bytes(out)


def find_framebuffer_device() -> Optional[str]:
    for dev in DEFAULT_FB_DEVICES:
        if dev and os.path.exists(dev):
            return dev
    return None


def find_keyboard_device() -> Optional[str]:
    """Locate the Cardputer Zero keyboard evdev node via env vars or /sys/class/input names."""
    for dev in DEFAULT_KBD_DEVICES:
        if dev and os.path.exists(dev):
            return dev

    # Inspect /sys/class/input/event*/device/name to prefer actual keyboards over IMUs/buttons
    sys_input = Path("/sys/class/input")
    if sys_input.is_dir():
        preferred_tokens = ("cardputer", "tca8418", "keyboard", "kbd", "keypad")
        candidates: List[Tuple[int, str]] = []
        for ev_dir in sorted(sys_input.glob("event*")):
            dev_node = f"/dev/input/{ev_dir.name}"
            if not os.path.exists(dev_node):
                continue
            name_file = ev_dir / "device" / "name"
            name = ""
            if name_file.is_file():
                try:
                    name = name_file.read_text(encoding="utf-8", errors="replace").strip().lower()
                except OSError:
                    pass
            score = 0
            for idx, tok in enumerate(preferred_tokens):
                if tok in name:
                    score = len(preferred_tokens) - idx
                    break
            if score > 0:
                candidates.append((score, dev_node))
        if candidates:
            candidates.sort(key=lambda x: -x[0])
            return candidates[0][1]
    return None


def apply_shift(key: str, shift_held: bool) -> str:
    if not shift_held or len(key) != 1:
        return key
    if key.isalpha():
        return key.upper()
    return _SHIFT_MAP.get(key, key)


class FramebufferStoreApp(RepoScreens):
    """320x170 direct-framebuffer UI for cz-batch-store (v2.1.0)."""

    def __init__(
        self,
        *,
        demo_mode: bool = False,
        dry_run: bool = False,
        source_mode: SourceMode = SourceMode.APT,
        auto_clean: bool = True,
    ) -> None:
        self.demo_mode = demo_mode
        self.dry_run = dry_run
        self.source_mode = source_mode
        self.auto_clean = auto_clean
        self.canvas = Canvas320x170()
        self.packages: List[StorePackage] = []
        self.packages_by_name: Dict[str, StorePackage] = {}
        self.selections: Dict[str, BatchAction] = {}
        self.filter_idx = 0
        self.category_idx = 0
        self.categories: List[str] = ["ALL"]
        self.search_query = ""
        self.searching = False
        self.cursor = 0
        self.scroll = 0
        self.modal_scroll = 0
        self.status_msg = ""
        self.mode = "LIST"  # LIST | DETAIL | CONFIRM | AUTH | PROGRESS | SUMMARY | HELP
        self.auth_password = ""
        self.auth_error = ""
        self.auth_next_action = ""  # "EXEC" | "SYNC"
        self.share_input = ""
        self.progress = ProgressUpdate(0.0, "Ready")
        self.last_summary: Optional[TransactionSummary] = None
        self.cancel_event = threading.Event()
        self._state_lock = threading.Lock()
        self._worker_thread: Optional[threading.Thread] = None
        self.shift_held = False
        self._dirty = True
        self.confirm_check = None  # apt's plan for the batch on the confirm screen
        self.reload_catalog()
        if not self.demo_mode:
            rec = reconcile_pending_journal()
            if rec.had_pending and rec.summary_message:
                for pkg_n, act in rec.remaining_actions.items():
                    if pkg_n in self.packages_by_name:
                        self.selections[pkg_n] = act
                self.status_msg = rec.summary_message[:21]

    def reload_catalog(self) -> None:
        if self.demo_mode:
            pkgs = load_demo_packages()
            fake_inst = {
                "cz-gpio-monitor": ("2.0.0", 250),
                "cz-retro-term": ("1.2.0", 1540),
                "cz-note-pad": ("0.8.1", 310),
            }
            self.packages = annotate_package_states(pkgs, installed_map=fake_inst)
        elif self.source_mode == SourceMode.APT:
            packages = load_store_packages()
            annotate_share_codes(packages)
            self.packages = annotate_package_states(packages)
        else:
            self.packages = annotate_package_states(load_cached_registry(self.source_mode))

        self.packages_by_name = {p.name: p for p in self.packages}
        self.selections = {k: v for k, v in self.selections.items() if k in self.packages_by_name}
        cats = sorted({p.effective_category for p in self.packages if p.effective_category})
        self.categories = ["ALL", *cats]
        self.category_idx = 0
        self.status_msg = f"{len(self.packages)} apps ({self.source_mode.value})" if self.packages else "Press s to sync"

    def filtered_packages(self) -> List[StorePackage]:
        flt = FILTERS[self.filter_idx]
        cat = self.categories[self.category_idx] if self.category_idx < len(self.categories) else "ALL"
        q = self.search_query.strip().lower()
        out: List[StorePackage] = []
        for p in self.packages:
            if flt == "AVAIL" and p.state != PackageState.AVAILABLE:
                continue
            if flt == "UPG" and p.state != PackageState.UPGRADABLE:
                continue
            if flt == "INST" and p.state not in (PackageState.INSTALLED, PackageState.UPGRADABLE):
                continue
            if flt == "QUEUE" and p.name not in self.selections:
                continue
            if cat != "ALL" and p.effective_category != cat:
                continue
            if q and (q not in p.name.lower() and q not in p.summary.lower()):
                continue
            out.append(p)
        return out

    def toggle_mark(self, pkg: StorePackage) -> None:
        cur = self.selections.get(pkg.name)
        if pkg.state == PackageState.AVAILABLE:
            if cur is None:
                self.selections[pkg.name] = BatchAction.INSTALL
            else:
                self.selections.pop(pkg.name, None)
        elif pkg.state == PackageState.INSTALLED:
            if cur is None:
                self.selections[pkg.name] = BatchAction.REMOVE
            else:
                self.selections.pop(pkg.name, None)
        else:
            if cur is None:
                self.selections[pkg.name] = BatchAction.UPGRADE
            elif cur == BatchAction.UPGRADE:
                self.selections[pkg.name] = BatchAction.REMOVE
            else:
                self.selections.pop(pkg.name, None)

    def _detail_lines(self, pkg: StorePackage) -> List[str]:
        lines = [
            f"Pkg : {pkg.name}",
            f"Ver : {pkg.display_version} ({pkg.state.value.upper()})",
            f"Cat : {pkg.effective_category}  Arch: {pkg.architecture}",
            f"Size: {format_bytes(pkg.estimated_install_bytes)} installed",
        ]
        if pkg.repo:
            lines.append(f"Repo: {pkg.repo} (not the official Store)")
        if pkg.maintainer:
            lines.append(f"By  : {pkg.maintainer}")
        if pkg.md5:
            lines.append(f"MD5 : {pkg.md5}")
        if pkg.depends:
            for dl in textwrap.wrap(f"Deps: {pkg.depends}", width=50):
                lines.append(dl)
        lines.append("")
        desc = pkg.description or pkg.summary or "No description."
        for raw_ln in desc.splitlines():
            for wl in textwrap.wrap(raw_ln, width=50) or [""]:
                lines.append(wl)
        return lines

    def render(self) -> Canvas320x170:
        c = self.canvas
        c.clear(COL_BG)
        if self.mode in REPO_MODES:
            return self.render_repos(c)
        disk = estimate_batch_disk_check(self.selections, self.packages_by_name, use_apt_simulate=False)

        # Header bar (y=0..15)
        hdr_col = COL_HEADER_WARN if disk.low_space_warning else COL_HEADER
        c.fill_rect(0, 0, FB_WIDTH, 16, hdr_col)
        src_short = "APT" if self.source_mode == SourceMode.APT else ("GLB" if self.source_mode == SourceMode.REGISTRY_GLOBAL else "CN")
        c.draw_text(4, 4, APP_TITLE, COL_HEADER_TEXT, max_chars=16)
        right = f"{src_short} {format_bytes(disk.free_bytes)} Q:{len(self.selections)}"
        c.draw_text(FB_WIDTH - len(right) * 6 - 4, 4, right, COL_HEADER_TEXT)

        if self.mode == "PROGRESS":
            with self._state_lock:
                prog = self.progress
                cancelling = self.cancel_event.is_set()
            c.draw_text(8, 34, "Running Batch Transaction...", COL_TEXT, max_chars=48)
            c.draw_text(8, 52, prog.phase, COL_CYAN, max_chars=50)
            c.fill_rect(8, 74, 304, 16, COL_BAR)
            fill_w = int(300 * max(0.0, min(100.0, prog.percent)) / 100.0)
            c.fill_rect(10, 76, fill_w, 12, COL_YELLOW if cancelling else COL_GREEN)
            c.draw_text(142, 98, f"{int(prog.percent):3d}%", COL_TEXT)
            c.fill_rect(0, 154, FB_WIDTH, 16, COL_BAR)
            foot = "Stopping after the current step..." if cancelling else "ESC:Cancel (never interrupts dpkg)"
            c.draw_text(4, 158, foot, COL_YELLOW, max_chars=52)
            return c

        if self.mode == "SHARE":
            c.draw_text(8, 28, "Batch Share Codes (Key 5)", COL_CYAN, max_chars=50)
            c.draw_text(8, 44, "Enter space-separated Hub codes:", COL_TEXT, max_chars=50)
            c.fill_rect(8, 62, 304, 18, COL_BAR)
            c.draw_text(14, 67, f"{self.share_input}_", COL_YELLOW, max_chars=48)
            c.fill_rect(0, 154, FB_WIDTH, 16, COL_BAR)
            c.draw_text(4, 158, "ENTER:Queue  BKSP:Del  ESC:Back", COL_CYAN)
            return c

        if self.mode == "AUTH":
            c.draw_text(8, 28, "Administrator Password Required", COL_YELLOW, max_chars=50)
            c.draw_text(8, 44, "Enter sudo password for APT:", COL_TEXT, max_chars=50)
            c.fill_rect(8, 62, 304, 18, COL_BAR)
            masked = ("*" * len(self.auth_password)) + "_"
            c.draw_text(14, 67, masked, COL_CYAN, max_chars=48)
            if self.auth_error:
                c.draw_text(8, 90, self.auth_error, COL_RED, max_chars=50)
            c.fill_rect(0, 154, FB_WIDTH, 16, COL_BAR)
            c.draw_text(4, 158, "ENTER:Submit  BKSP:Del  ESC:Cancel", COL_CYAN)
            return c

        if self.mode == "CONFIRM":
            sim_disk = self._plan()
            n_i = sum(1 for a in self.selections.values() if a == BatchAction.INSTALL)
            n_u = sum(1 for a in self.selections.values() if a == BatchAction.UPGRADE)
            n_r = sum(1 for a in self.selections.values() if a == BatchAction.REMOVE)
            c.draw_text(8, 22, f"Confirm: +{n_i} Inst  ^{n_u} Upg  -{n_r} Rem", COL_TEXT)
            tag = "APT" if sim_disk.apt_simulated else "EST"
            c.draw_text(
                8,
                36,
                f"Disk({tag}): {format_bytes(sim_disk.free_bytes)} -> {format_bytes(sim_disk.projected_free_bytes)}",
                COL_YELLOW if sim_disk.low_space_warning else COL_GREEN,
            )
            y = 52
            if sim_disk.low_space_warning:
                warn_mb = MIN_FREE_BYTES_AFTER_INSTALL // (1024 * 1024)
                c.draw_text(8, y, f"WARN: Free space < {warn_mb}MB!", COL_RED)
                y += 14

            if sim_disk.apt_error:
                c.draw_text(8, y, f"APT: {sim_disk.apt_error}", COL_RED, max_chars=50)
                y += 14
            if sim_disk.extra_removals:
                c.draw_text(8, y, f"ALSO REMOVES {len(sim_disk.extra_removals)} (listed first):", COL_RED, max_chars=50)
                y += 14

            items = [(n, BatchAction.REMOVE) for n in sim_disk.extra_removals] + sorted(self.selections.items())
            max_rows = max(1, (150 - y) // 13)
            self.modal_scroll = max(0, min(self.modal_scroll, max(0, len(items) - max_rows)))
            for name, act in items[self.modal_scroll : self.modal_scroll + max_rows]:
                mark = "+" if act == BatchAction.INSTALL else ("^" if act == BatchAction.UPGRADE else "-")
                mcol = COL_GREEN if act == BatchAction.INSTALL else (COL_YELLOW if act == BatchAction.UPGRADE else COL_RED)
                c.draw_text(8, y, f"[{mark}]", mcol)
                pkg = self.packages_by_name.get(name)
                source = f" <{pkg.repo}>" if pkg and pkg.repo else ""
                c.draw_text(30, y, name[: 44 - len(source)] + source, COL_YELLOW if source else COL_TEXT, max_chars=44)
                y += 13

            c.fill_rect(0, 154, FB_WIDTH, 16, COL_BAR)
            scroll_hint = f" j/k:{self.modal_scroll + 1}/{len(items)}" if len(items) > max_rows else ""
            c.draw_text(4, 158, f"y:Proceed  n/ESC:Cancel{scroll_hint}", COL_CYAN, max_chars=52)
            return c

        if self.mode == "SUMMARY" and self.last_summary is not None:
            s = self.last_summary
            c.draw_text(8, 22, f"Done: {len(s.succeeded)} OK, {len(s.failed)} Failed", COL_GREEN if s.all_ok else COL_YELLOW)
            y = 36
            if s.used_fallback:
                c.draw_text(8, y, "Fault-tolerant 1-by-1 fallback used", COL_YELLOW)
                y += 13
            if s.cancelled:
                c.draw_text(8, y, "Cancelled (dpkg recovery completed)", COL_RED)
                y += 13

            max_rows = max(1, (150 - y) // 13)
            self.modal_scroll = max(0, min(self.modal_scroll, max(0, len(s.outcomes) - max_rows)))
            for o in s.outcomes[self.modal_scroll : self.modal_scroll + max_rows]:
                col = COL_GREEN if o.success else COL_RED
                c.draw_text(8, y, f"{'OK ' if o.success else 'ERR'} {o.package}: {o.message}", col, max_chars=50)
                y += 13

            c.fill_rect(0, 154, FB_WIDTH, 16, COL_BAR)
            scroll_hint = f" j/k:{self.modal_scroll + 1}/{len(s.outcomes)}" if len(s.outcomes) > max_rows else ""
            c.draw_text(4, 158, f"ENTER/ESC:Back{scroll_hint}", COL_CYAN, max_chars=52)
            return c

        if self.mode == "DETAIL":
            visible = self.filtered_packages()
            if visible and 0 <= self.cursor < len(visible):
                lines = self._detail_lines(visible[self.cursor])
            else:
                lines = ["No package selected."]
            max_rows = 10
            self.modal_scroll = max(0, min(self.modal_scroll, max(0, len(lines) - max_rows)))
            y = 22
            for ln in lines[self.modal_scroll : self.modal_scroll + max_rows]:
                c.draw_text(6, y, ln, COL_CYAN if y == 22 else COL_TEXT, max_chars=51)
                y += 13
            c.fill_rect(0, 154, FB_WIDTH, 16, COL_BAR)
            c.draw_text(4, 158, "j/k:Scroll  SPC:Mark  ENTER/ESC:Back", COL_CYAN, max_chars=52)
            return c

        if self.mode == "HELP":
            lines = [
                f"CZ Batch Store v{__version__} (320x170 FB)",
                "j/k/Up/Dn:Move  SPC:Mark  ENT:Info",
                "l or /:Search  f:Filter  g:Category",
                "m:Mirror  u:AllUpg  a:AllNew  c:Clr",
                "s:Sync  e:Exp  i:Imp  x:Run  q:Quit",
                "r:Repositories (add, remove)",
            ]
            y = 24
            for ln in lines:
                c.draw_text(8, y, ln, COL_TEXT, max_chars=50)
                y += 18
            c.fill_rect(0, 154, FB_WIDTH, 16, COL_BAR)
            c.draw_text(4, 158, "ENTER/ESC:Close Help", COL_CYAN)
            return c

        # LIST mode
        visible = self.filtered_packages()
        if not visible:
            self.cursor = 0
            self.scroll = 0
        else:
            self.cursor = max(0, min(self.cursor, len(visible) - 1))

        # Sub-bar (y=16..29)
        c.fill_rect(0, 16, FB_WIDTH, 14, COL_BAR)
        if self.searching:
            c.draw_text(4, 19, f"Find: {self.search_query}_", COL_YELLOW, max_chars=36)
            c.draw_text(228, 19, "ENT:OK ESC:Clr", COL_DIM)
        else:
            flt = FILTERS[self.filter_idx]
            cat = self.categories[self.category_idx]
            q_part = f" /{self.search_query}" if self.search_query else ""
            c.draw_text(4, 19, f"[{flt} / {cat}] {len(visible)}/{len(self.packages)}{q_part}", COL_CYAN, max_chars=30)
            c.draw_text(192, 19, self.status_msg, COL_DIM, max_chars=21)

        # 7 visible rows (y=32..129, 14px each)
        rows_visible = 7
        if self.cursor < self.scroll:
            self.scroll = self.cursor
        elif self.cursor >= self.scroll + rows_visible:
            self.scroll = self.cursor - rows_visible + 1

        if not visible:
            c.draw_text(10, 60, "No Store apps. Press 's' to sync.", COL_DIM)
        else:
            for i in range(rows_visible):
                idx = self.scroll + i
                if idx >= len(visible):
                    break
                pkg = visible[idx]
                act = self.selections.get(pkg.name)
                ry = 32 + i * 14
                if idx == self.cursor:
                    c.fill_rect(0, ry, FB_WIDTH, 13, COL_ROW_SEL)
                mark = "[+]" if act == BatchAction.INSTALL else ("[^]" if act == BatchAction.UPGRADE else ("[-]" if act == BatchAction.REMOVE else "[ ]"))
                mcol = COL_GREEN if act == BatchAction.INSTALL else (COL_YELLOW if act == BatchAction.UPGRADE else (COL_RED if act == BatchAction.REMOVE else COL_DIM))
                c.draw_text(4, ry + 3, mark, mcol)
                c.draw_text(26, ry + 3, pkg.name, COL_TEXT, max_chars=25)
                c.draw_text(184, ry + 3, pkg.version, COL_DIM, max_chars=11)
                badge = "UPG" if pkg.state == PackageState.UPGRADABLE else ("INS" if pkg.state == PackageState.INSTALLED else "NEW")
                bcol = COL_YELLOW if pkg.state == PackageState.UPGRADABLE else (COL_CYAN if pkg.state == PackageState.INSTALLED else COL_GREEN)
                c.draw_text(258, ry + 3, badge, bcol)
                c.draw_text(282, ry + 3, format_bytes(pkg.estimated_install_bytes), COL_DIM, max_chars=6)

        # Detail strip (y=132..153)
        c.fill_rect(0, 132, FB_WIDTH, 22, (20, 30, 44))
        c.fill_rect(0, 132, FB_WIDTH, 1, COL_BORDER)
        if visible:
            cur = visible[self.cursor]
            c.draw_text(4, 135, f"{cur.name} {cur.display_version} [{cur.effective_category}]", COL_CYAN, max_chars=52)
            c.draw_text(4, 145, cur.summary or "No description", COL_TEXT, max_chars=52)

        # Footer keybar (y=154..169)
        c.fill_rect(0, 154, FB_WIDTH, 16, COL_BAR)
        c.draw_text(4, 158, "SPC:Mk l:Fnd f:Flt g:Cat m:Mir x:Run h:Hlp q:Q", COL_TEXT, max_chars=52)
        return c

    def _flush_to_fb(self, fb_mmap: mmap.mmap, fb_info: FramebufferInfo) -> None:
        raw = self.canvas.to_bgra32() if fb_info.bpp == 32 else self.canvas.to_rgb565(bgr=fb_info.bgr)
        px_bytes = 4 if fb_info.bpp == 32 else 2
        row_bytes = FB_WIDTH * px_bytes
        if fb_info.line_length == row_bytes:
            fb_mmap.seek(0)
            fb_mmap.write(raw[: len(fb_mmap)])
        else:
            # Handle padded stride cleanly
            for y in range(min(FB_HEIGHT, fb_info.height)):
                dst_off = y * fb_info.line_length
                if dst_off + row_bytes > len(fb_mmap):
                    break
                fb_mmap.seek(dst_off)
                fb_mmap.write(raw[y * row_bytes : (y + 1) * row_bytes])

    def _plan(self):
        """Simulating is slow, so do it once per visit to the confirm screen."""
        if self.confirm_check is None:
            self.confirm_check = estimate_batch_disk_check(
                self.selections, self.packages_by_name, use_apt_simulate=not self.demo_mode
            )
        return self.confirm_check

    def take_redraw(self) -> bool:
        """True once after anything on screen may have changed."""
        dirty, self._dirty = self._dirty, False
        return dirty

    def _needs_sudo_auth(self) -> bool:
        return not (self.demo_mode or self.dry_run or is_root() or has_passwordless_sudo())

    def _start_sync_worker(self) -> None:
        self.mode = "PROGRESS"
        self.cancel_event.clear()
        with self._state_lock:
            self.progress = ProgressUpdate(20.0, f"Syncing {self.source_mode.value}...")

        def _worker() -> None:
            if self.demo_mode:
                time.sleep(0.1)
                msg = "Demo catalog ready"
            elif self.source_mode == SourceMode.APT:
                ok, msg = sync_store_repo()
                if ok:
                    sync_share_codes()
            else:
                _, msg = sync_registry(self.source_mode)
            with self._state_lock:
                self.reload_catalog()
                self.status_msg = msg[:21]
                self.mode = "LIST"
                self._dirty = True

        def _safe_worker() -> None:
            try:
                _worker()
            except Exception as exc:  # noqa: BLE001 - must leave the progress page
                with self._state_lock:
                    self.status_msg = f"Sync err: {exc}"[:21]
                    self.mode = "LIST"
                    self._dirty = True

        self._worker_thread = threading.Thread(target=_safe_worker, daemon=True)
        self._worker_thread.start()

    def _start_batch_worker(self) -> None:
        self.mode = "PROGRESS"
        self.cancel_event.clear()
        with self._state_lock:
            self.progress = ProgressUpdate(0.0, "Starting batch...")

        def _on_prog(upd: ProgressUpdate) -> None:
            with self._state_lock:
                self.progress = upd
                self._dirty = True

        allowed = set(self.confirm_check.extra_removals) if self.confirm_check else set()

        def _finish(summary: TransactionSummary) -> None:
            with self._state_lock:
                self.last_summary = summary
                self.selections.clear()
                self.confirm_check = None
                try:
                    self.reload_catalog()
                finally:
                    self.modal_scroll = 0
                    self.mode = "SUMMARY"
                    self._dirty = True

        def _worker() -> None:
            if self.demo_mode:
                def _demo_runner(cmd, log_cb, prog_cb, cancel_ev):
                    for pct, phase in ((25.0, "Downloading archives..."), (65.0, "Unpacking packages..."), (95.0, "Cleaning cache...")):
                        if cancel_ev and cancel_ev.is_set():
                            return 1, ["Cancelled"], True
                        if prog_cb:
                            prog_cb(ProgressUpdate(pct, phase))
                        time.sleep(0.15)
                    return 0, ["[DEMO] OK"], False

                summary = execute_batch(
                    self.selections,
                    packages_by_name=self.packages_by_name,
                    source_mode=self.source_mode,
                    dry_run=True,
                    auto_clean=self.auto_clean,
                    progress=_on_prog,
                    cancel_event=self.cancel_event,
                    cmd_runner=_demo_runner,
                )
            else:
                summary = execute_batch(
                    self.selections,
                    packages_by_name=self.packages_by_name,
                    source_mode=self.source_mode,
                    dry_run=self.dry_run,
                    auto_clean=self.auto_clean,
                    progress=_on_prog,
                    cancel_event=self.cancel_event,
                    allowed_removals=allowed,
                )
            _finish(summary)

        def _safe_worker() -> None:
            try:
                _worker()
            except Exception as exc:  # noqa: BLE001 - must leave the progress page
                _finish(crashed_summary(self.selections, exc))

        self._worker_thread = threading.Thread(target=_safe_worker, daemon=True)
        self._worker_thread.start()

    def handle_key(self, key: str) -> bool:
        """Process a logical key name. Returns True if app should exit."""
        self._dirty = True
        if self.mode == "PROGRESS":
            if key == "ESC":
                self.cancel_event.set()
            return False

        if self.mode == "SHARE":
            if key == "ESC":
                self.share_input = ""
                self.mode = "LIST"
            elif key == "BACKSPACE":
                self.share_input = self.share_input[:-1]
            elif key == "ENTER":
                tokens = [t for part in self.share_input.split(",") for t in part.split() if t.strip()]
                matched, unknown = resolve_share_codes(tokens, self.packages)
                queued = 0
                for p in matched:
                    if p.state == PackageState.UPGRADABLE:
                        self.selections[p.name] = BatchAction.UPGRADE
                        queued += 1
                    elif p.state == PackageState.AVAILABLE:
                        self.selections[p.name] = BatchAction.INSTALL
                        queued += 1
                self.status_msg = f"Codes:{queued}q" + (f" {len(unknown)}?" if unknown else "")
                self.share_input = ""
                self.mode = "LIST"
            elif key == "SPACE":
                self.share_input += " "
            elif len(key) == 1:
                self.share_input += apply_shift(key, self.shift_held).upper()
            return False

        if self.mode == "AUTH":
            if key == "ESC":
                self.auth_password = ""
                self.auth_error = ""
                self.mode = "LIST"
            elif key == "BACKSPACE":
                self.auth_password = self.auth_password[:-1]
            elif key == "ENTER":
                ok = authenticate_sudo_password(self.auth_password)
                self.auth_password = ""
                if ok:
                    self.auth_error = ""
                    if self.auth_next_action == "REPO":
                        self._start_repo_worker()
                    elif self.auth_next_action == "SYNC":
                        self._start_sync_worker()
                    else:
                        self._start_batch_worker()
                else:
                    self.auth_error = "Incorrect password. Try again."
            elif len(key) == 1:
                self.auth_password += apply_shift(key, self.shift_held)
            return False

        if self.mode in REPO_MODES:
            self.handle_repo_key(key)
            return False

        if self.mode == "HELP":
            if key in ("ENTER", "ESC", "4", "q", "SPACE"):
                self.mode = "LIST"
            return False

        if self.mode == "SUMMARY":
            if key in ("UP", "k", "p"):
                self.modal_scroll = max(0, self.modal_scroll - 1)
            elif key in ("DOWN", "j", "n"):
                self.modal_scroll += 1
            elif key in ("ENTER", "ESC", "4", "q", "SPACE"):
                self.mode = "LIST"
            return False

        if self.mode == "DETAIL":
            visible = self.filtered_packages()
            if key in ("UP", "k", "p"):
                self.modal_scroll = max(0, self.modal_scroll - 1)
            elif key in ("DOWN", "j", "n"):
                self.modal_scroll += 1
            elif key == "SPACE" and visible:
                self.toggle_mark(visible[self.cursor])
            elif key in ("ENTER", "ESC", "4", "q"):
                self.mode = "LIST"
            return False

        if self.mode == "CONFIRM":
            if key in ("UP", "k", "p"):
                self.modal_scroll = max(0, self.modal_scroll - 1)
            elif key in ("DOWN", "j", "n"):
                self.modal_scroll += 1
            elif key in ("ESC", "4", "q") or (key == "n" and not self.selections):
                self.mode = "LIST"
                self.status_msg = "Cancelled"
            elif key == "n":
                self.mode = "LIST"
                self.status_msg = "Cancelled"
            elif key == "y":
                if self._needs_sudo_auth():
                    self.auth_next_action = "EXEC"
                    self.auth_password = ""
                    self.auth_error = ""
                    self.mode = "AUTH"
                else:
                    self._start_batch_worker()
            return False

        # LIST mode — Search sub-mode
        if self.searching:
            if key == "ENTER":
                self.searching = False
            elif key == "ESC":
                self.search_query = ""
                self.searching = False
                self.cursor = 0
            elif key == "BACKSPACE":
                self.search_query = self.search_query[:-1]
                self.cursor = 0
            elif len(key) == 1:
                self.search_query += apply_shift(key, self.shift_held)
                self.cursor = 0
            return False

        visible = self.filtered_packages()
        if key == "q":
            return True
        if key == "ESC":
            if self.search_query:
                self.search_query = ""
                self.cursor = 0
            else:
                self.status_msg = "Press q to quit"
        elif key in ("UP", "k", "p") and visible:
            self.cursor = max(0, self.cursor - 1)
        elif key in ("DOWN", "j", "n") and visible:
            self.cursor = min(len(visible) - 1, self.cursor + 1)
        elif key == "SPACE" and visible:
            self.toggle_mark(visible[self.cursor])
        elif key == "ENTER" and visible:
            self.modal_scroll = 0
            self.mode = "DETAIL"
        elif key in ("/", "l"):
            self.searching = True
        elif key in ("f", "TAB"):
            self.filter_idx = (self.filter_idx + 1) % len(FILTERS)
            self.cursor = 0
        elif key == "g":
            self.category_idx = (self.category_idx + 1) % len(self.categories)
            self.cursor = 0
        elif key == "m":
            idx = (SOURCES.index(self.source_mode) + 1) % len(SOURCES)
            self.source_mode = SOURCES[idx]
            self.reload_catalog()
            # Auto-sync on first switch to an uncached registry mirror
            if not self.demo_mode and self.source_mode != SourceMode.APT and not self.packages:
                self._start_sync_worker()
        elif key == "u":
            n = 0
            for p in self.packages:
                if p.state == PackageState.UPGRADABLE:
                    self.selections[p.name] = BatchAction.UPGRADE
                    n += 1
            self.status_msg = f"Marked {n} upg"
        elif key == "a":
            n = 0
            for p in visible:
                if p.state == PackageState.AVAILABLE:
                    self.selections[p.name] = BatchAction.INSTALL
                    n += 1
            self.status_msg = f"Marked {n} new"
        elif key == "c":
            self.selections.clear()
            self.status_msg = "Cleared"
        elif key == "e":
            n, _ = export_installed_store_apps(self.packages, DEFAULT_EXPORT_PATH)
            self.status_msg = f"Exported {n} apps"
        elif key == "i":
            saved = next((f for f in (DEFAULT_EXPORT_PATH, LEGACY_EXPORT_PATH) if f.is_file()), None)
            if saved is None:
                self.status_msg = "No saved profile"
            else:
                try:
                    sels, _, missing = plan_import_selections(saved, self.packages_by_name)
                except (OSError, ValueError):
                    self.status_msg = f"Bad file: {saved.name}"
                else:
                    self.selections.update(sels)
                    self.status_msg = f"Imported {len(sels)}" + (f", {len(missing)} missing" if missing else "")
        elif key == "r":
            self.open_repos()
        elif key == "s":
            if self.source_mode == SourceMode.APT and self._needs_sudo_auth():
                self.auth_next_action = "SYNC"
                self.auth_password = ""
                self.auth_error = ""
                self.mode = "AUTH"
            else:
                self._start_sync_worker()
        elif key == "x" and self.selections:
            self.modal_scroll = 0
            self.confirm_check = None
            self.mode = "CONFIRM"
        elif key == "4":
            if self.search_query:
                self.search_query = ""
                self.cursor = 0
        elif key == "5":
            self.share_input = ""
            self.mode = "SHARE"
        elif key == "6" and visible:
            p = visible[self.cursor]
            if p.state == PackageState.AVAILABLE:
                self.selections[p.name] = BatchAction.INSTALL
                self.status_msg = f"+{p.name[:18]}"
        elif key == "7" and visible:
            p = visible[self.cursor]
            if p.state == PackageState.UPGRADABLE:
                self.selections[p.name] = BatchAction.UPGRADE
                self.status_msg = f"^{p.name[:18]}"
        elif key == "8" and visible:
            p = visible[self.cursor]
            if p.state in (PackageState.INSTALLED, PackageState.UPGRADABLE):
                self.selections[p.name] = BatchAction.REMOVE
                self.status_msg = f"-{p.name[:18]}"
        elif key == "h":
            self.mode = "HELP"
        return False

    def run(self) -> int:
        fb_dev = find_framebuffer_device()
        kbd_dev = find_keyboard_device()
        if not fb_dev or not kbd_dev:
            raise RuntimeError(f"Framebuffer ({fb_dev}) or evdev keyboard ({kbd_dev}) not found.")

        ev_fmt = "llHHI"  # 64-bit Linux struct input_event (24 bytes)
        ev_size = struct.calcsize(ev_fmt)

        fb_fd = os.open(fb_dev, os.O_RDWR)
        kbd_fd = os.open(kbd_dev, os.O_RDONLY | os.O_NONBLOCK)
        try:
            fb_info = probe_fb_info(fb_fd, fb_dev)
            fb_size = fb_info.line_length * fb_info.height
            fb_mm = mmap.mmap(fb_fd, fb_size, mmap.MAP_SHARED, mmap.PROT_WRITE | mmap.PROT_READ)
            try:
                while True:
                    if self.take_redraw():
                        self.render()
                        self._flush_to_fb(fb_mm, fb_info)
                    ready, _, _ = select.select([kbd_fd], [], [], 0.1)
                    if not ready:
                        continue
                    data = os.read(kbd_fd, ev_size)
                    if len(data) < ev_size:
                        continue
                    _, _, ev_type, code, value = struct.unpack(ev_fmt, data[:ev_size])
                    if ev_type != 1:
                        continue
                    if code in (KEY_LEFTSHIFT, KEY_RIGHTSHIFT):
                        self.shift_held = value in (1, 2)
                        continue
                    if value not in (1, 2):
                        continue
                    key = _EVDEV_KEYMAP.get(code)
                    if not key:
                        continue
                    if self.handle_key(key):
                        return 0
            finally:
                fb_mm.close()
        finally:
            os.close(fb_fd)
            os.close(kbd_fd)


def launch_fbui(
    *,
    demo_mode: bool = False,
    dry_run: bool = False,
    source_mode: SourceMode = SourceMode.APT,
    auto_clean: bool = True,
) -> int:
    app = FramebufferStoreApp(
        demo_mode=demo_mode,
        dry_run=dry_run,
        source_mode=source_mode,
        auto_clean=auto_clean,
    )
    return app.run()
