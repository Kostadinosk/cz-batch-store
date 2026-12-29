# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Konstantinos Kourtis
"""Crash-safe 3-stage pending transaction journal and startup reconciliation.

Mirrors the official CardputerZero/Store resilience pattern:
1. Stage 1 (prepare): Write pending.json atomically before privileged APT execution.
2. Stage 2 (execute): Run privileged batch APT transaction.
3. Stage 3 (reconcile/clear): Clear pending.json on completion; if interrupted (e.g.
   power loss / dead battery), reconcile actual dpkg state on next launch and either
   clear cleanly (if all outcomes are settled or provably unchanged) or surface
   remaining interrupted items for recovery.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

from . import config
from .dpkg_state import compare_versions, get_half_configured, get_installed_packages
from .models import BatchAction, StorePackage


@dataclass
class ReconciliationReport:
    """Outcome of reconciling a leftover pending.json journal on startup."""

    had_pending: bool = False
    cleared: bool = False
    completed_pkgs: List[str] = field(default_factory=list)
    unchanged_pkgs: List[str] = field(default_factory=list)
    remaining_actions: Dict[str, BatchAction] = field(default_factory=dict)
    half_configured: List[str] = field(default_factory=list)
    summary_message: str = ""


_held: set[Path] = set()


@contextlib.contextmanager
def batch_lock(journal_path: Optional[Path] = None) -> Iterator[bool]:
    """Yield True if no other cz-batch-store is running a batch."""
    path = (journal_path or config.PENDING_JOURNAL_PATH).with_suffix(".lock")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fh = path.open("a")
    except OSError:
        yield True
        return
    with fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True


def _read_entries(path: Path) -> List[dict]:
    try:
        entries = json.loads(path.read_text(encoding="utf-8", errors="replace")).get("entries", [])
    except (OSError, ValueError, AttributeError):
        return []
    return [e for e in entries if isinstance(e, dict) and e.get("package")] if isinstance(entries, list) else []


def _write_entries(path: Path, entries: List[dict]) -> None:
    if not entries:
        clear_pending_journal(path)
        return
    payload = {"schema_version": 1, "started_at": datetime.now(timezone.utc).isoformat(), "entries": entries}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(tmp_path, path)


def finish_pending_journal(done: Sequence[str], journal_path: Optional[Path] = None) -> None:
    """Drop the entries for packages whose outcome has been reported."""
    path = journal_path or config.PENDING_JOURNAL_PATH
    if path.is_file():
        _write_entries(path, [e for e in _read_entries(path) if e["package"] not in done])


def write_pending_journal(
    selections: Mapping[str, BatchAction],
    packages_by_name: Optional[Mapping[str, StorePackage]] = None,
    *,
    installed_map: Optional[Mapping[str, Tuple[str, int]]] = None,
    journal_path: Optional[Path] = None,
) -> Path:
    """Atomically write pending transaction journal prior to privileged APT execution."""
    if installed_map is None:
        installed_map = get_installed_packages()

    journal_path = journal_path or config.PENDING_JOURNAL_PATH
    entries = []
    for name, action in sorted(selections.items()):
        before_ver = installed_map[name][0] if name in installed_map else None
        target_ver = packages_by_name[name].version if (packages_by_name and name in packages_by_name) else None
        entries.append(
            {
                "package": name,
                "action": action.value,
                "before_version": before_ver,
                "target_version": target_ver,
            }
        )

    # Keep whatever an earlier interrupted batch still owes.
    earlier = [e for e in _read_entries(journal_path) if e["package"] not in selections] if journal_path.is_file() else []
    _write_entries(journal_path, earlier + entries)
    return journal_path


def clear_pending_journal(journal_path: Optional[Path] = None) -> None:
    """Remove pending transaction journal once transaction is finalized."""
    try:
        (journal_path or config.PENDING_JOURNAL_PATH).unlink(missing_ok=True)
    except OSError:
        pass


def reconcile_pending_journal(
    *,
    installed_map: Optional[Mapping[str, Tuple[str, int]]] = None,
    half_configured: Optional[Sequence[str]] = None,
    journal_path: Optional[Path] = None,
) -> ReconciliationReport:
    """Compare a leftover pending.json with dpkg. Unfinished actions stay recorded."""
    journal_path = journal_path or config.PENDING_JOURNAL_PATH
    if not journal_path.is_file():
        return ReconciliationReport()
    with batch_lock(journal_path) as idle:
        if not idle:  # That batch is still running; the journal is its own.
            return ReconciliationReport()
        return _reconcile(journal_path, installed_map, half_configured)


def _reconcile(
    journal_path: Path,
    installed_map: Optional[Mapping[str, Tuple[str, int]]],
    half_configured: Optional[Sequence[str]],
) -> ReconciliationReport:
    report = ReconciliationReport()
    if not journal_path.is_file():
        return report

    report.had_pending = True
    try:
        payload = json.loads(journal_path.read_text(encoding="utf-8", errors="replace"))
        entries = payload.get("entries", [])
        if not isinstance(entries, list) or not entries:
            clear_pending_journal(journal_path)
            report.cleared = True
            return report
    except (OSError, ValueError):
        clear_pending_journal(journal_path)
        report.cleared = True
        report.summary_message = "Cleared corrupt pending journal."
        return report

    if installed_map is None:
        installed_map = get_installed_packages()
    if half_configured is None:
        half_configured = get_half_configured()
    report.half_configured = sorted(half_configured)

    for item in entries:
        if not isinstance(item, dict):
            continue
        pkg = str(item.get("package", "")).strip()
        act_str = str(item.get("action", "")).strip()
        if not pkg or act_str not in ("install", "upgrade", "remove"):
            continue
        action = BatchAction(act_str)
        before_ver = item.get("before_version")
        target_ver = item.get("target_version")
        now_ver = installed_map[pkg][0] if pkg in installed_map else None

        if action == BatchAction.INSTALL:
            if now_ver is not None:
                report.completed_pkgs.append(pkg)
            elif before_ver is None:
                report.unchanged_pkgs.append(pkg)
                report.remaining_actions[pkg] = action
        elif action == BatchAction.REMOVE:
            if now_ver is None:
                report.completed_pkgs.append(pkg)
            elif now_ver == before_ver:
                report.unchanged_pkgs.append(pkg)
                report.remaining_actions[pkg] = action
        elif action == BatchAction.UPGRADE:
            if now_ver is not None and (
                (target_ver and compare_versions(now_ver, target_ver) >= 0)
                or (before_ver and compare_versions(now_ver, before_ver) > 0)
            ):
                report.completed_pkgs.append(pkg)
            else:
                report.unchanged_pkgs.append(pkg)
                report.remaining_actions[pkg] = action

    _write_entries(journal_path, [e for e in entries if isinstance(e, dict) and e.get("package") in report.remaining_actions])
    if not report.remaining_actions:
        report.cleared = True
        report.summary_message = f"Recovered: {len(report.completed_pkgs)} interrupted app(s) already settled."
    else:
        report.summary_message = (
            f"Interrupted batch: {len(report.completed_pkgs)} done, {len(report.remaining_actions)} unfinished."
        )
    if report.half_configured:
        report.summary_message += f" Half-configured: {', '.join(report.half_configured)}."

    return report
