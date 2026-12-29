# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Konstantinos Kourtis
"""Data models for Cardputer Zero Store packages, disk checks, progress, and transactions."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Optional


class PackageState(str, Enum):
    AVAILABLE = "available"
    INSTALLED = "installed"
    UPGRADABLE = "upgradable"


class BatchAction(str, Enum):
    INSTALL = "install"
    UPGRADE = "upgrade"
    REMOVE = "remove"


class SourceMode(str, Enum):
    APT = "apt"
    REGISTRY_GLOBAL = "registry-global"
    REGISTRY_CN = "registry-cn"


@dataclass
class StorePackage:
    """Represents a single package published in the Cardputer Zero Store."""

    name: str
    version: str
    architecture: str = "arm64"
    section: str = "misc"
    category: str = ""
    installed_size_kb: int = 0
    download_size_bytes: int = 0
    summary: str = ""
    description: str = ""
    maintainer: str = ""
    homepage: str = ""
    filename: str = ""
    depends: str = ""
    download_url: str = ""
    md5: str = ""
    sha256: str = ""
    icon_url: str = ""
    share_code: str = ""
    app_uuid: str = ""
    review_status: str = "approved"
    repo: str = ""  # name of an added repository; empty for the official Store

    # Runtime state populated by dpkg_state
    installed_version: Optional[str] = None
    installed_disk_kb: int = 0
    state: PackageState = PackageState.AVAILABLE

    @property
    def effective_category(self) -> str:
        return (self.category or self.section or "misc").strip().lower()

    @property
    def is_approved(self) -> bool:
        return self.review_status.strip().lower() == "approved"

    @property
    def estimated_install_bytes(self) -> int:
        """Estimated disk space required on rootfs in bytes (3x the download when not published)."""
        if self.installed_size_kb > 0:
            return self.installed_size_kb * 1024
        return 3 * max(0, self.download_size_bytes)

    @property
    def estimated_remove_bytes(self) -> int:
        """Estimated disk space freed on removal in bytes."""
        kb = self.installed_disk_kb or self.installed_size_kb
        return max(0, kb) * 1024

    @property
    def display_version(self) -> str:
        if self.state == PackageState.UPGRADABLE and self.installed_version:
            return f"{self.installed_version}->{self.version}"
        return self.version


@dataclass
class DiskCheckResult:
    """Result of evaluating available disk space against a planned batch."""

    total_bytes: int
    free_bytes: int
    net_delta_bytes: int
    archive_bytes: int = 0
    projected_free_bytes: int = 0
    min_free_threshold_bytes: int = 512 * 1024 * 1024
    low_space_warning: bool = False
    apt_simulated: bool = False
    extra_removals: list[str] = field(default_factory=list)  # removed by apt, not selected
    apt_error: str = ""


@dataclass
class ProgressUpdate:
    """Structured real-time progress parsed from APT::Status-Fd."""

    percent: float
    phase: str
    package: str = ""
    raw_line: str = ""


@dataclass
class PackageOpOutcome:
    """Result of executing an action on a single package."""

    package: str
    action: BatchAction
    success: bool
    message: str = ""


@dataclass
class TransactionSummary:
    """Aggregate result of a batch transaction (including any fallback retries)."""

    used_fallback: bool = False
    cancelled: bool = False
    cleaned_cache: bool = False
    outcomes: list[PackageOpOutcome] = field(default_factory=list)
    log_lines: list[str] = field(default_factory=list)

    @property
    def succeeded(self) -> list[PackageOpOutcome]:
        return [o for o in self.outcomes if o.success]

    @property
    def failed(self) -> list[PackageOpOutcome]:
        return [o for o in self.outcomes if not o.success]

    @property
    def all_ok(self) -> bool:
        return (not self.cancelled) and (len(self.failed) == 0)
