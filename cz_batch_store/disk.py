"""Disk space inspection, apt-get --simulate dependency accounting, and <512 MB guard."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from typing import Mapping, Optional, Tuple

from .config import MIN_FREE_BYTES_AFTER_INSTALL, ROOTFS_PATH
from .models import BatchAction, DiskCheckResult, StorePackage

_SIZE_UNIT_MULT = {
    "b": 1,
    "kb": 1000,
    "kib": 1024,
    "mb": 1000**2,
    "mib": 1024**2,
    "gb": 1000**3,
    "gib": 1024**3,
}

_RE_ADDITIONAL = re.compile(
    r"After this operation,\s+([0-9][0-9.,]*)\s*([kKmMgG]?i?[bB])\s+of additional disk space will be used",
    re.IGNORECASE,
)
_RE_FREED = re.compile(
    r"After this operation,\s+([0-9][0-9.,]*)\s*([kKmMgG]?i?[bB])\s+disk space will be freed",
    re.IGNORECASE,
)
_RE_ARCHIVE = re.compile(
    r"Need to get\s+([0-9][0-9.,]*)\s*([kKmMgG]?i?[bB])(?:/[0-9.,]+\s*[kKmMgG]?i?[bB])?\s+of archives",
    re.IGNORECASE,
)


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


def _parse_apt_size(num_str: str, unit_str: str) -> int:
    clean_num = num_str.replace(",", "")
    try:
        val = float(clean_num)
    except ValueError:
        return 0
    mult = _SIZE_UNIT_MULT.get(unit_str.lower(), 1)
    return int(round(val * mult))


def parse_apt_simulate_output(output: str) -> Optional[Tuple[int, int]]:
    """Parse `apt-get --simulate` output -> (net_delta_bytes, archive_bytes) or None."""
    net_delta: Optional[int] = None
    m_add = _RE_ADDITIONAL.search(output)
    if m_add:
        net_delta = _parse_apt_size(m_add.group(1), m_add.group(2))
    else:
        m_free = _RE_FREED.search(output)
        if m_free:
            net_delta = -_parse_apt_size(m_free.group(1), m_free.group(2))

    archive_bytes = 0
    m_arch = _RE_ARCHIVE.search(output)
    if m_arch:
        archive_bytes = _parse_apt_size(m_arch.group(1), m_arch.group(2))

    if net_delta is None:
        return None
    return net_delta, archive_bytes


def probe_apt_disk_delta(
    selections: Mapping[str, BatchAction],
    *,
    timeout: int = 12,
) -> Optional[Tuple[int, int]]:
    """Run `apt-get --simulate` to compute exact transitive dependency + archive disk usage."""
    if not selections or not shutil.which("apt-get"):
        return None

    total_net = 0
    total_archive = 0
    any_simulated = False

    env = os.environ.copy()
    env["LC_ALL"] = "C"

    for action in (BatchAction.REMOVE, BatchAction.UPGRADE, BatchAction.INSTALL):
        pkgs = sorted(name for name, act in selections.items() if act == action)
        if not pkgs:
            continue
        if action == BatchAction.REMOVE:
            cmd = ["apt-get", "--simulate", "remove", *pkgs]
        elif action == BatchAction.UPGRADE:
            cmd = ["apt-get", "--simulate", "install", "--only-upgrade", *pkgs]
        else:
            cmd = ["apt-get", "--simulate", "install", "--no-install-recommends", *pkgs]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=env,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None

        parsed = parse_apt_simulate_output(proc.stdout + "\n" + proc.stderr)
        if parsed is None:
            continue
        any_simulated = True
        total_net += parsed[0]
        total_archive += parsed[1]

    if not any_simulated:
        return None
    return total_net, total_archive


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

    if use_apt_simulate and selections:
        probed = probe_apt_disk_delta(selections)
        if probed is not None:
            net_delta, archive_bytes = probed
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
    )
