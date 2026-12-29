# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Konstantinos Kourtis
"""Disk space inspection, apt-get --simulate dependency accounting, and <512 MB guard."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from typing import Mapping, Optional

from .config import MIN_FREE_BYTES_AFTER_INSTALL, ROOTFS_PATH
from .dpkg_state import get_installed_packages
from .models import BatchAction, DiskCheckResult, StorePackage

def get_disk_usage(path: str = ROOTFS_PATH) -> tuple[int, int]:
    """Return (total_bytes, available_bytes) for the filesystem containing `path`."""
    st = os.statvfs(path)
    total = st.f_blocks * st.f_frsize
    available = st.f_bavail * st.f_frsize
    return total, available


def format_bytes(num_bytes: int) -> str:
    """Format a byte count compactly for small displays (e.g., '512M', '1.4G')."""
    sign = "-" if num_bytes < 0 else ""
    val = float(abs(num_bytes))
    for unit in ("B", "K", "M", "G", "T"):
        if val < 1024.0 or unit == "T":
            if unit in ("B", "K"):
                return f"{sign}{int(round(val))}{unit}"
            if val >= 100:
                return f"{sign}{int(round(val))}{unit}"
            return f"{sign}{val:.1f}{unit}"
        val /= 1024.0
    return f"{sign}{int(val)}T"


_RE_INST = re.compile(r"^Inst (\S+) (?:\[[^\]]*\] )?\((\S+)")
_RE_REMV = re.compile(r"^(?:Remv|Purg) (\S+)")


@dataclass
class AptProbe:
    net_delta_bytes: int = 0
    archive_bytes: int = 0
    extra_removals: list[str] = field(default_factory=list)
    error: str = ""


def _run(cmd: list[str], timeout: int) -> subprocess.CompletedProcess:
    env = dict(os.environ, LC_ALL="C")
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env, check=False, stdin=subprocess.DEVNULL)


def _sizes(wanted: Mapping[str, str], timeout: int) -> dict[str, tuple[int, int]]:
    """{name: (installed_bytes, download_bytes)} for the exact versions apt would install."""
    if not wanted:
        return {}
    shown = _run(["apt-cache", "show", *(f"{n}={v}" for n, v in wanted.items())], timeout).stdout
    sizes: dict[str, tuple[int, int]] = {}
    for stanza in shown.split("\n\n"):
        fields = dict(line.split(": ", 1) for line in stanza.splitlines() if ": " in line and not line.startswith(" "))
        name = fields.get("Package")
        if name in wanted and fields.get("Version") == wanted[name]:
            download = int(fields.get("Size") or 0)
            installed = int(fields.get("Installed-Size") or 0) * 1024
            sizes[name] = (installed or 3 * download, download)
    return sizes


def probe_apt_disk_delta(selections: Mapping[str, BatchAction], *, timeout: int = 60) -> Optional[AptProbe]:
    """Simulate the whole batch: everything apt would add or remove, not just what was picked."""
    if not selections or not shutil.which("apt-get"):
        return None
    args = [n + ("-" if a == BatchAction.REMOVE else "") for n, a in sorted(selections.items())]
    try:
        proc = _run(["apt-get", "--simulate", "install", "--no-install-recommends", *args], timeout)
        if proc.returncode != 0:
            errors = [ln for ln in (proc.stdout + proc.stderr).splitlines() if ln.startswith("E:")]
            return AptProbe(error=errors[0] if errors else "apt-get could not plan this batch")
        installs: dict[str, str] = {}
        removals: list[str] = []
        for line in proc.stdout.splitlines():
            if m := _RE_INST.match(line):
                installs[m.group(1)] = m.group(2)
            elif m := _RE_REMV.match(line):
                removals.append(m.group(1))
        sizes = _sizes(installs, timeout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None

    installed = get_installed_packages()
    probe = AptProbe(extra_removals=sorted(n for n in removals if selections.get(n) != BatchAction.REMOVE))
    for name in installs:
        new, download = sizes.get(name, (0, 0))
        old = installed.get(name, ("", 0))[1] * 1024
        probe.net_delta_bytes += new - old
        probe.archive_bytes += download
    probe.net_delta_bytes -= sum(installed.get(n, ("", 0))[1] * 1024 for n in removals)
    return probe


def estimate_batch_disk_check(
    selections: Mapping[str, BatchAction],
    packages_by_name: Mapping[str, StorePackage],
    *,
    path: str = ROOTFS_PATH,
    min_free_bytes: int = MIN_FREE_BYTES_AFTER_INSTALL,
    use_apt_simulate: bool = False,
) -> DiskCheckResult:
    """Evaluate projected free space after executing the planned batch.

    When `use_apt_simulate=True` (used on confirmation screen / CLI), queries
    `apt-get --simulate` first to include transitive Debian dependencies and
    temporary `/var/cache/apt/archives` download overhead. Falls back cleanly
    to `Installed-Size` + `Size` metadata when offline or in demo mode.
    """
    total, free = get_disk_usage(path)
    has_install_or_upgrade = any(
        act in (BatchAction.INSTALL, BatchAction.UPGRADE) for act in selections.values()
    )

    apt_simulated = False
    net_delta = 0
    archive_bytes = 0
    extra_removals: list[str] = []
    apt_error = ""

    if use_apt_simulate and selections:
        probed = probe_apt_disk_delta(selections)
        if probed is not None:
            apt_error = probed.error
            if not apt_error:
                net_delta, archive_bytes = probed.net_delta_bytes, probed.archive_bytes
                extra_removals = probed.extra_removals
                apt_simulated = True

    if not apt_simulated:
        for pkg_name, action in selections.items():
            pkg = packages_by_name.get(pkg_name)
            if pkg is None:
                continue
            if action == BatchAction.INSTALL:
                net_delta += pkg.estimated_install_bytes
                archive_bytes += pkg.download_size_bytes
            elif action == BatchAction.UPGRADE:
                delta = pkg.estimated_install_bytes - pkg.estimated_remove_bytes
                net_delta += max(0, delta)
                archive_bytes += pkg.download_size_bytes
            elif action == BatchAction.REMOVE:
                net_delta -= pkg.estimated_remove_bytes

    # Peak consumption during unpack includes temporary .deb archive cache
    peak_consumption = net_delta + archive_bytes if has_install_or_upgrade else net_delta
    projected_free = max(0, free - peak_consumption)
    low_space_warning = has_install_or_upgrade and (projected_free < min_free_bytes)

    return DiskCheckResult(
        total_bytes=total,
        free_bytes=free,
        net_delta_bytes=net_delta,
        archive_bytes=archive_bytes,
        projected_free_bytes=projected_free,
        min_free_threshold_bytes=min_free_bytes,
        low_space_warning=low_space_warning,
        apt_simulated=apt_simulated,
        extra_removals=extra_removals,
        apt_error=apt_error,
    )
