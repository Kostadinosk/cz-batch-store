# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2027 Konstantinos Kourtis
"""Configuration constants, mirror URLs, hardware paths, state paths, and privilege helpers."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

APP_ID = "cz-batch-store"
APP_TITLE = "CZ Batch Store"

# Official Cardputer Zero APT repository (Aliyun OSS mirror)
REPO_URL = "https://cardputer-zero-repo.oss-cn-shenzhen.aliyuncs.com/packages"
REPO_DIST = "stable"
REPO_COMPONENT = "main"
REPO_SOURCE_LINE = f"deb [trusted=yes] {REPO_URL} {REPO_DIST} {REPO_COMPONENT}"
REPO_SOURCE_FILE = Path("/etc/apt/sources.list.d/cardputerzero.list")

# Official Store JSON registries (global cardputer.cc + CN Aliyun OSS)
REGISTRY_GLOBAL_URL = "https://cardputer.cc/generated/registry.json"
REGISTRY_CN_URL = "https://cardputer-zero-repo.oss-cn-shenzhen.aliyuncs.com/packages/cn/registry.json"

# APT list prefix matching the Aliyun OSS mirror in /var/lib/apt/lists/
APT_LISTS_DIR = Path("/var/lib/apt/lists")
REPO_LIST_HOST_PREFIX = "cardputer-zero-repo.oss-cn-shenzhen.aliyuncs.com_packages"

# APT/dpkg lock files checked before starting batch transactions
APT_LOCK_FILES = (
    Path("/var/lib/dpkg/lock-frontend"),
    Path("/var/lib/dpkg/lock"),
    Path("/var/lib/apt/lists/lock"),
)

# User config, cache, and crash-safe state directories
CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / APP_ID
CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / APP_ID
STATE_DIR = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")) / APP_ID
DEFAULT_EXPORT_PATH = CONFIG_DIR / "setup.json"
LEGACY_EXPORT_PATH = CONFIG_DIR / "installed-apps.txt"
PENDING_JOURNAL_PATH = STATE_DIR / "pending.json"

# Debian package name rules. Names from the network reach file paths and apt's argv.
PACKAGE_NAME_RE = re.compile(r"[a-z0-9][a-z0-9+.-]+")

# Passed through `env`, because sudo drops the caller's environment.
APT_ENV = (
    "DEBIAN_FRONTEND=noninteractive",
    "APT_LISTCHANGES_FRONTEND=none",
    "NEEDRESTART_MODE=a",
    "LC_ALL=C",
)

# Disk space safety floor (512 MiB in bytes)
MIN_FREE_BYTES_AFTER_INSTALL = 512 * 1024 * 1024
ROOTFS_PATH = "/"

# Cardputer Zero display & input defaults
FB_WIDTH = 320
FB_HEIGHT = 170
DEFAULT_FB_DEVICES = (
    os.environ.get("APPLAUNCH_LINUX_FBDEV_DEVICE", ""),
    os.environ.get("LV_LINUX_FBDEV_DEVICE", ""),
    "/dev/fb_lcd",
    "/dev/fb0",
)
DEFAULT_KBD_DEVICES = (
    os.environ.get("APPLAUNCH_LINUX_KEYBOARD_DEVICE", ""),
    os.environ.get("LV_LINUX_KEYBOARD_DEVICE", ""),
    "/dev/input/cardputer-zero-internal",
    "/dev/input/by-path/platform-3f804000.i2c-event",
)


def is_root() -> bool:
    """Return True if the current process runs as UID 0."""
    return os.geteuid() == 0


def has_passwordless_sudo() -> bool:
    """Return True if sudo -n true succeeds without prompting."""
    if is_root():
        return True
    if not shutil.which("sudo"):
        return False
    try:
        res = subprocess.run(
            ["sudo", "-n", "true"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def authenticate_sudo_password(password: str) -> bool:
    """Validate and cache sudo credentials via `sudo -S -v` for TTY-less framebuffer mode."""
    if is_root():
        return True
    if not shutil.which("sudo"):
        return False
    try:
        res = subprocess.run(
            ["sudo", "-S", "-v"],
            input=password + "\n",
            text=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def ensure_sudo() -> bool:
    """Ask for the sudo password up front; later calls use `sudo -n` and never prompt."""
    if has_passwordless_sudo():
        return True
    if not sys.stdin.isatty():
        return False
    try:
        return subprocess.run(["sudo", "-v"], check=False).returncode == 0
    except OSError:
        return False


def privilege_prefix() -> list[str]:
    """Return ['sudo', '-n'] when not root, or [] when already root.

    `-n` makes an expired ticket an error instead of a password prompt nobody can see.
    """
    if is_root():
        return []
    if shutil.which("sudo"):
        return ["sudo", "-n"]
    return []
    if shutil.which("sudo"):
        return ["sudo"]
    return []
