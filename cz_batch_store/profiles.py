# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Konstantinos Kourtis
"""Export and import installed Cardputer Zero Store app profiles for post-flash restores."""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Tuple

from . import repos
from .config import DEFAULT_EXPORT_PATH, PACKAGE_NAME_RE
from .models import BatchAction, PackageState, StorePackage


def export_installed_store_apps(
    packages: Iterable[StorePackage],
    output_path: Path = DEFAULT_EXPORT_PATH,
) -> Tuple[int, Path]:
    """Save the installed Store apps: a setup file with repositories for .json, else plain names."""
    packages = list(packages)
    installed = sorted(
        p.name
        for p in packages
        if p.state in (PackageState.INSTALLED, PackageState.UPGRADABLE)
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if output_path.suffix.lower() == ".json":
        sources = {p.name: p.repo or "official" for p in packages}
        data = {
            "version": 1,
            "repos": [asdict(r) for r in repos.load_repos()],
            "apps": [{"name": n, "repo": sources[n]} for n in installed],
        }
        output_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        return len(installed), output_path
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [
        f"# Cardputer Zero Store App Profile (exported {stamp})",
        "# Restore with: cz-batch-store --import <this-file>",
        *installed,
        "",
    ]
    output_path.write_text("\n".join(lines), encoding="utf-8")
    return len(installed), output_path


def _read_setup(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError, RecursionError) as exc:
        raise ValueError(f"Cannot read {path.name}: {exc}") from exc
    if not isinstance(data, dict) or not all(isinstance(data.get(k, []), list) for k in ("repos", "apps")):
        raise ValueError(f"{path.name} is not a CZ Batch Store setup file")
    return data


def repos_in_file(path: Path) -> List[repos.Repo]:
    """Repositories a setup file names, checked but not added."""
    if path.suffix.lower() != ".json":
        return []
    return [repos.from_dict(entry) for entry in _read_setup(path).get("repos", [])]


def _wanted(path: Path) -> List[Tuple[str, str]]:
    """(name, repository) pairs; the repository is empty for plain-text profiles."""
    if path.suffix.lower() == ".json":
        entries = _read_setup(path).get("apps", [])
        if not all(isinstance(e, dict) and PACKAGE_NAME_RE.fullmatch(str(e.get("name", ""))) for e in entries):
            raise ValueError(f"{path.name} lists an app without a valid name")
        pairs = [(e["name"], str(e.get("repo", "official"))) for e in entries]
    else:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        pairs = [(line.split("#", 1)[0].strip(), "") for line in lines]
    unique: Dict[str, str] = {}
    for name, source in pairs:
        if name:
            unique.setdefault(name, source)
    return list(unique.items())


def parse_profile_file(profile_path: Path) -> List[str]:
    """Package names from a setup file or a plain-text profile."""
    return [name for name, _ in _wanted(profile_path)]


def plan_import_selections(
    profile_path: Path,
    packages_by_name: Mapping[str, StorePackage],
) -> Tuple[Dict[str, BatchAction], List[str], List[str]]:
    """Build batch selections from a setup or profile file.

    Returns: (selections, already_up_to_date, missing_from_store)
    """
    selections: Dict[str, BatchAction] = {}
    up_to_date: List[str] = []
    missing: List[str] = []

    for name, wanted in _wanted(profile_path):
        pkg = packages_by_name.get(name)
        # An added repository never stands in for the source the file asked for.
        if pkg is None or (wanted and pkg.repo and pkg.repo != wanted):
            missing.append(name)
        elif pkg.state == PackageState.AVAILABLE:
            selections[name] = BatchAction.INSTALL
        elif pkg.state == PackageState.UPGRADABLE:
            selections[name] = BatchAction.UPGRADE
        else:
            up_to_date.append(name)

    return selections, up_to_date, missing
