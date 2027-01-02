# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2027 Konstantinos Kourtis
"""APT repository registration, scoped sync, and strict Store index parsing."""

from __future__ import annotations

import gzip
import lzma
import shutil
import subprocess
from pathlib import Path
from typing import Callable, Iterable, List, Optional

from .config import (
    APT_LISTS_DIR,
    REPO_LIST_HOST_PREFIX,
    REPO_SOURCE_FILE,
    REPO_SOURCE_LINE,
    privilege_prefix,
)
from .config import APT_ENV, PACKAGE_NAME_RE
from . import repos
from .dpkg_state import compare_versions
from .models import StorePackage

LogCallback = Callable[[str], None]


def is_repo_registered(source_file: Path = REPO_SOURCE_FILE) -> bool:
    """Return True if the official Cardputer Zero APT repo line is registered."""
    if not source_file.exists():
        return False
    try:
        content = source_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    for line in content.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "cardputer-zero-repo.oss-cn-shenzhen.aliyuncs.com/packages" in stripped:
            return True
    return False


def ensure_repo_registered(
    source_file: Path = REPO_SOURCE_FILE,
    log: Optional[LogCallback] = None,
) -> tuple[bool, str]:
    """Ensure /etc/apt/sources.list.d/cardputerzero.list contains the official repo."""
    if is_repo_registered(source_file):
        return True, f"Repo already registered in {source_file}"

    entry_text = f"# Official M5Stack Cardputer Zero Store APT Repository\n{REPO_SOURCE_LINE}\n"
    try:
        source_file.parent.mkdir(parents=True, exist_ok=True)
        source_file.write_text(entry_text, encoding="utf-8")
        if log:
            log(f"Registered repo in {source_file}")
        return True, f"Registered repo in {source_file}"
    except PermissionError:
        pass

    # Fallback via sudo tee when running as non-root
    prefix = privilege_prefix()
    if not prefix:
        return False, f"Permission denied writing {source_file} and sudo unavailable."

    try:
        proc = subprocess.run(
            [*prefix, "tee", str(source_file)],
            input=entry_text,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if proc.returncode == 0:
            if log:
                log(f"Registered repo in {source_file} via sudo")
            return True, f"Registered repo in {source_file}"
        err = (proc.stderr or proc.stdout).strip()
        return False, f"Failed to write {source_file}: {err}"
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"Failed to write {source_file}: {exc}"


def sync_store_repo(
    source_file: Path = REPO_SOURCE_FILE,
    log: Optional[LogCallback] = None,
) -> tuple[bool, str]:
    """Register (if needed) and run a fast scoped `apt-get update` for the Store repo only."""
    ok, msg = ensure_repo_registered(source_file=source_file, log=log)
    if not ok:
        return False, msg
    if log:
        log("Syncing Cardputer Zero Store index...")
    ok, msg = sync_source(source_file, log=log)
    if not ok:
        return ok, msg
    failed = []
    for extra in repos.load_repos():
        if log:
            log(f"Syncing repository {extra.name}...")
        if not sync_source(repos.source_file(extra), log=log)[0]:
            failed.append(extra.name)
    if failed:
        return True, f"Store synced; failed: {', '.join(failed)}"
    return True, "Store repository synced."


def add_repository(added: "repos.Repo", log: Optional[LogCallback] = None) -> tuple[bool, str]:
    """Add and sync. A new repository apt cannot read is taken out again, or every later update fails."""
    existed = added in repos.load_repos()
    repos.add_repo(added)
    ok, msg = sync_source(repos.source_file(added), log=log)
    if not ok and not existed:
        repos.remove_repo(added.name)
    return ok, msg


def sync_source(source_file: Path, log: Optional[LogCallback] = None) -> tuple[bool, str]:
    """`apt-get update` for one source file only."""
    prefix = privilege_prefix()
    cmd = [
        *prefix,
        "env",
        *APT_ENV,
        "apt-get",
        "update",
        f"-o=Dir::Etc::sourcelist={source_file}",
        "-o=Dir::Etc::sourceparts=-",
        "-o=APT::Get::List-Cleanup=0",
    ]
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        lines: list[str] = []
        assert proc.stdout is not None
        for line in proc.stdout:
            clean = line.rstrip("\n")
            lines.append(clean)
            if log:
                log(clean)
        rc = proc.wait(timeout=120)
        # apt-get update exits 0 even when the download failed and the old index stays.
        failed = [ln for ln in lines if ln.startswith(("Err:", "E:", "W: Failed to fetch"))]
        if rc == 0 and not failed:
            return True, "Synced."
        lines = failed or lines
        tail = " | ".join(lines[-3:]) if lines else f"exit code {rc}"
        return False, f"apt-get update failed: {tail}"
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"apt-get update error: {exc}"


def find_store_index_files(lists_dir: Path = APT_LISTS_DIR) -> List[Path]:
    """Locate strictly the Cardputer Zero Store APT Packages files in /var/lib/apt/lists."""
    if not lists_dir.is_dir():
        return []
    matches: List[Path] = []
    for entry in sorted(lists_dir.iterdir()):
        if not entry.is_file():
            continue
        name = entry.name
        if not name.startswith(REPO_LIST_HOST_PREFIX):
            continue
        # Match *Packages, *Packages.gz, *Packages.xz, *Packages.lz4 (skip Release/InRelease/Icons)
        if "_Packages" in name and not name.endswith(".FAILED"):
            matches.append(entry)
    return matches


def _read_index_file(path: Path) -> str:
    """Read plain, gzip, xz, or lz4 APT Packages index file."""
    suffix = path.suffix.lower()
    if suffix == ".gz":
        with gzip.open(path, "rt", encoding="utf-8", errors="replace") as fh:
            return fh.read()
    if suffix == ".xz":
        with lzma.open(path, "rt", encoding="utf-8", errors="replace") as fh:
            return fh.read()
    if suffix == ".lz4":
        apt_helper = Path("/usr/lib/apt/apt-helper")
        if apt_helper.exists():
            res = subprocess.run(
                [str(apt_helper), "cat-file", str(path)],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if res.returncode == 0:
                return res.stdout
        if shutil.which("lz4cat"):
            res = subprocess.run(
                ["lz4cat", str(path)],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if res.returncode == 0:
                return res.stdout
        return ""
    return path.read_text(encoding="utf-8", errors="replace")


def parse_packages_text(raw_text: str) -> List[StorePackage]:
    """Parse deb822 Packages stanzas into deduplicated StorePackage entries (highest version wins)."""
    by_name: dict[str, StorePackage] = {}
    stanzas = raw_text.replace("\r\n", "\n").split("\n\n")

    for stanza in stanzas:
        if not stanza.strip():
            continue
        fields: dict[str, str] = {}
        current_key: Optional[str] = None
        for line in stanza.splitlines():
            if not line:
                continue
            if line[0] in (" ", "\t") and current_key is not None:
                cont = line.strip()
                if cont == ".":
                    fields[current_key] += "\n"
                else:
                    fields[current_key] += "\n" + cont
            elif ":" in line:
                k, v = line.split(":", 1)
                current_key = k.strip().lower()
                fields[current_key] = v.strip()

        pkg_name = fields.get("package", "").strip()
        version = fields.get("version", "").strip()
        if not PACKAGE_NAME_RE.fullmatch(pkg_name) or not version:
            continue

        desc_full = fields.get("description", "").strip()
        desc_lines = desc_full.splitlines()
        summary = desc_lines[0].strip() if desc_lines else ""

        def _safe_int(val: str) -> int:
            try:
                return int(val.strip())
            except (ValueError, AttributeError):
                return 0

        pkg = StorePackage(
            name=pkg_name,
            version=version,
            architecture=fields.get("architecture", "arm64"),
            section=fields.get("section", "misc"),
            installed_size_kb=_safe_int(fields.get("installed-size", "0")),
            download_size_bytes=_safe_int(fields.get("size", "0")),
            summary=summary,
            description=desc_full,
            maintainer=fields.get("maintainer", ""),
            homepage=fields.get("homepage", ""),
            filename=fields.get("filename", ""),
            depends=fields.get("depends", ""),
        )

        existing = by_name.get(pkg_name)
        if existing is None or compare_versions(existing.version, pkg.version) < 0:
            by_name[pkg_name] = pkg

    return sorted(by_name.values(), key=lambda p: p.name.lower())


def _parse_files(paths: Iterable[Path]) -> List[StorePackage]:
    chunks: list[str] = []
    for path in paths:
        try:
            text = _read_index_file(path)
        except OSError:
            continue
        if text:
            chunks.append(text)
    return parse_packages_text("\n\n".join(chunks))


def load_store_packages(lists_dir: Path = APT_LISTS_DIR) -> List[StorePackage]:
    """The Store's packages plus those of added repositories, never Debian's own.

    A name the Store has always means the Store's package.
    """
    extra: dict[str, StorePackage] = {}
    for added in repos.load_repos():
        prefix = repos.lists_prefix(added)
        files = sorted(lists_dir.glob("*")) if lists_dir.is_dir() else []
        for pkg in _parse_files(f for f in files if f.name.startswith(prefix) and "_Packages" in f.name and not f.name.endswith(".FAILED")):
            pkg.repo = added.name
            if pkg.name not in extra or compare_versions(extra[pkg.name].version, pkg.version) < 0:
                extra[pkg.name] = pkg
    merged = {**extra, **{p.name: p for p in _parse_files(find_store_index_files(lists_dir))}}
    return sorted(merged.values(), key=lambda p: p.name.lower())


def load_demo_packages() -> List[StorePackage]:
    """Return a realistic offline sample catalog for preview/testing without a live repo."""
    sample_index = """Package: cz-wifi-scanner
Version: 1.4.2
Architecture: arm64
Section: net
Installed-Size: 420
Size: 138400
Maintainer: M5Stack Community <dev@cardputerzero.org>
Description: Compact Wi-Fi scanner and channel analyzer for Cardputer Zero
 Displays nearby 2.4GHz SSIDs, RSSI bars, and encryption types on the 320x170 LCD.

Package: cz-lora-chat
Version: 0.9.5
Architecture: arm64
Section: comm
Installed-Size: 890
Size: 312000
Maintainer: M5Stack Community <dev@cardputerzero.org>
Description: Off-grid LoRa mesh messenger client
 Keyboard-driven LoRa chat with channel presets and message history.

Package: cz-gpio-monitor
Version: 2.1.0
Architecture: arm64
Section: utils
Installed-Size: 260
Size: 84200
Maintainer: M5Stack <support@m5stack.com>
Description: Live EXT 14-pin & Grove GPIO pin monitor
 Inspect and toggle GPIO pins, I2C buses, and 5V Grove power.

Package: cz-retro-term
Version: 1.2.0
Architecture: arm64
Section: utils
Installed-Size: 1540
Size: 510000
Maintainer: M5Stack Community <dev@cardputerzero.org>
Description: Lightweight framebuffer terminal emulator
 Optimized font metrics for 320x170 ST7789v3 panel.

Package: cz-ble-hid
Version: 1.0.3
Architecture: arm64
Section: net
Installed-Size: 640
Size: 198000
Maintainer: M5Stack Community <dev@cardputerzero.org>
Description: Bluetooth HID keyboard & macro pad
 Turn Cardputer Zero into a programmable BLE keyboard.

Package: cz-cam-snap
Version: 1.1.0
Architecture: arm64
Section: graphics
Installed-Size: 2400
Size: 880000
Maintainer: M5Stack <support@m5stack.com>
Description: Quick IMX219 8MP camera capture utility
 Fast viewfinder and burst photo capture to ~/Pictures.

Package: cz-note-pad
Version: 0.8.1
Architecture: arm64
Section: editors
Installed-Size: 310
Size: 96000
Maintainer: M5Stack Community <dev@cardputerzero.org>
Description: Pocket Markdown note editor
 Fast keyboard-first scratchpad with auto-save.
"""
    pkgs = parse_packages_text(sample_index)
    demo_codes = {
        "cz-wifi-scanner": "WIFI01",
        "cz-lora-chat": "LORA02",
        "cz-gpio-monitor": "GPIO03",
        "cz-retro-term": "TERM04",
        "cz-ble-hid": "BLE005",
        "cz-cam-snap": "CAM006",
        "cz-note-pad": "NOTE07",
    }
    for p in pkgs:
        p.share_code = demo_codes.get(p.name, "")
    return pkgs
