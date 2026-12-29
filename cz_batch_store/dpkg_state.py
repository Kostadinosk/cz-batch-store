# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Konstantinos Kourtis
"""Installed package inspection and Debian version comparison."""

from __future__ import annotations

import re
import shutil
import subprocess
from typing import Dict, Iterable, Tuple

from .models import PackageState, StorePackage


def get_installed_packages() -> Dict[str, Tuple[str, int]]:
    """Return {package_name: (version, installed_size_kb)} for installed packages."""
    if not shutil.which("dpkg-query"):
        return {}
    try:
        proc = subprocess.run(
            [
                "dpkg-query",
                "-W",
                "-f=${Package}\t${Status}\t${Version}\t${Installed-Size}\n",
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {}

    installed: Dict[str, Tuple[str, int]] = {}
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 4:
            continue
        name, status, version, size_str = parts[0], parts[1], parts[2], parts[3]
        if "install ok installed" not in status:
            continue
        try:
            size_kb = int(size_str) if size_str.strip() else 0
        except ValueError:
            size_kb = 0
        installed[name] = (version.strip(), size_kb)
    return installed


def get_half_configured() -> list[str]:
    """Packages a crash or power cut left unpacked but not configured."""
    if not shutil.which("dpkg-query"):
        return []
    try:
        proc = subprocess.run(
            ["dpkg-query", "-W", "-f=${Package}\t${Status}\n"], capture_output=True, text=True, timeout=15, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return []
    broken = ("half-installed", "half-configured", "unpacked", "triggers-awaited", "triggers-pending")
    out = []
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and parts[1].split()[-1:] and parts[1].split()[-1] in broken:
            out.append(parts[0])
    return out


def _split_debian_version(ver: str) -> Tuple[int, str, str]:
    epoch = 0
    rest = ver.strip()
    if ":" in rest:
        ep_str, rest = rest.split(":", 1)
        try:
            epoch = int(ep_str)
        except ValueError:
            epoch = 0
    if "-" in rest:
        upstream, revision = rest.rsplit("-", 1)
    else:
        upstream, revision = rest, ""
    return epoch, upstream, revision


def _char_order(ch: str) -> int:
    if ch == "~":
        return -1
    if ch == "":
        return 0
    if ch.isalpha():
        return ord(ch)
    return ord(ch) + 256


def _cmp_debian_part(a: str, b: str) -> int:
    """Compare Debian upstream or revision strings per Debian Policy 5.6.12."""
    i = j = 0
    len_a, len_b = len(a), len(b)
    while i < len_a or j < len_b:
        # Compare non-digit prefix
        while (i < len_a and not a[i].isdigit()) or (j < len_b and not b[j].isdigit()):
            ca = a[i] if (i < len_a and not a[i].isdigit()) else ""
            cb = b[j] if (j < len_b and not b[j].isdigit()) else ""
            if ca != cb:
                oa, ob = _char_order(ca), _char_order(cb)
                return -1 if oa < ob else 1
            if ca:
                i += 1
            if cb:
                j += 1
        # Compare numeric segment
        start_i = i
        while i < len_a and a[i].isdigit():
            i += 1
        start_j = j
        while j < len_b and b[j].isdigit():
            j += 1
        na = int(a[start_i:i]) if start_i < i else 0
        nb = int(b[start_j:j]) if start_j < j else 0
        if na != nb:
            return -1 if na < nb else 1
    return 0


def compare_versions(v1: str, v2: str) -> int:
    """Compare two Debian version strings. Returns -1 if v1 < v2, 0 if equal, 1 if v1 > v2."""
    if v1 == v2:
        return 0
    e1, u1, r1 = _split_debian_version(v1)
    e2, u2, r2 = _split_debian_version(v2)
    if e1 != e2:
        return -1 if e1 < e2 else 1
    cu = _cmp_debian_part(u1, u2)
    if cu != 0:
        return cu
    return _cmp_debian_part(r1, r2)


def annotate_package_states(
    packages: Iterable[StorePackage],
    installed_map: Dict[str, Tuple[str, int]] | None = None,
) -> list[StorePackage]:
    """Attach installed_version and PackageState to each StorePackage."""
    if installed_map is None:
        installed_map = get_installed_packages()

    result: list[StorePackage] = []
    for pkg in packages:
        if pkg.name in installed_map:
            inst_ver, inst_kb = installed_map[pkg.name]
            pkg.installed_version = inst_ver
            pkg.installed_disk_kb = inst_kb
            if compare_versions(inst_ver, pkg.version) < 0:
                pkg.state = PackageState.UPGRADABLE
            else:
                pkg.state = PackageState.INSTALLED
        else:
            pkg.installed_version = None
            pkg.installed_disk_kb = 0
            pkg.state = PackageState.AVAILABLE
        result.append(pkg)
    return result
