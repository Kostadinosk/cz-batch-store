# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Konstantinos Kourtis
"""Export and import installed Cardputer Zero Store app profiles for post-flash restores."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Tuple

from .config import DEFAULT_EXPORT_PATH
from .models import BatchAction, PackageState, StorePackage


def export_installed_store_apps(
    packages: Iterable[StorePackage],
    output_path: Path = DEFAULT_EXPORT_PATH,
) -> Tuple[int, Path]:
    """Write all currently installed Store package names to a plain-text profile file."""
    installed = sorted(
        p.name
        for p in packages
        if p.state in (PackageState.INSTALLED, PackageState.UPGRADABLE)
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [
        f"# Cardputer Zero Store App Profile (exported {stamp})",
        "# Restore with: cz-batch-store --import <this-file>",
        *installed,
        "",
    ]
    output_path.write_text("\n".join(lines), encoding="utf-8")
    return len(installed), output_path


def parse_profile_file(profile_path: Path) -> List[str]:
    """Parse package names from an exported profile file (ignoring comments & blank lines)."""
    raw = profile_path.read_text(encoding="utf-8", errors="replace")
    names: List[str] = []
    seen: set[str] = set()
    for line in raw.splitlines():
        clean = line.split("#", 1)[0].strip()
        if not clean or clean in seen:
            continue
        seen.add(clean)
        names.append(clean)
    return names


def plan_import_selections(
    profile_path: Path,
    packages_by_name: Mapping[str, StorePackage],
) -> Tuple[Dict[str, BatchAction], List[str], List[str]]:
    """Build batch selections from a profile file.

    Returns: (selections, already_up_to_date, missing_from_store)
    """
    names = parse_profile_file(profile_path)
    selections: Dict[str, BatchAction] = {}
    up_to_date: List[str] = []
    missing: List[str] = []

    for name in names:
        pkg = packages_by_name.get(name)
        if pkg is None:
            missing.append(name)
        elif pkg.state == PackageState.AVAILABLE:
            selections[name] = BatchAction.INSTALL
        elif pkg.state == PackageState.UPGRADABLE:
            selections[name] = BatchAction.UPGRADE
        else:
            up_to_date.append(name)

    return selections, up_to_date, missing
