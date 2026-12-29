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

import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Tuple

from .config import PENDING_JOURNAL_PATH
from .dpkg_state import compare_versions, get_installed_packages
from .models import BatchAction, StorePackage


@dataclass
class ReconciliationReport:
    """Outcome of reconciling a leftover pending.json journal on startup."""

    had_pending: bool = False
    cleared: bool = False
    completed_pkgs: List[str] = field(default_factory=list)
    unchanged_pkgs: List[str] = field(default_factory=list)
    remaining_actions: Dict[str, BatchAction] = field(default_factory=dict)
    summary_message: str = ""


def write_pending_journal(
    selections: Mapping[str, BatchAction],
    packages_by_name: Optional[Mapping[str, StorePackage]] = None,
    *,
    installed_map: Optional[Mapping[str, Tuple[str, int]]] = None,
    journal_path: Path = PENDING_JOURNAL_PATH,
) -> Path:
    """Atomically write pending transaction journal prior to privileged APT execution."""
    if installed_map is None:
        installed_map = get_installed_packages()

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

    payload = {
        "schema_version": 1,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "entries": entries,
    }
    journal_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = journal_path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(tmp_path, journal_path)
    return journal_path


def clear_pending_journal(journal_path: Path = PENDING_JOURNAL_PATH) -> None:
    """Remove pending transaction journal once transaction is finalized."""
    try:
        journal_path.unlink(missing_ok=True)
    except OSError:
        pass


def reconcile_pending_journal(
    *,
    installed_map: Optional[Mapping[str, Tuple[str, int]]] = None,
    journal_path: Path = PENDING_JOURNAL_PATH,
) -> ReconciliationReport:
    """Inspect any leftover pending.json and reconcile against live dpkg installed state."""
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

    # Clear journal cleanly when all actions completed OR provably left state unchanged
    if not report.remaining_actions:
        clear_pending_journal(journal_path)
        report.cleared = True
        report.summary_message = f"Recovered: {len(report.completed_pkgs)} interrupted app(s) already settled."
    elif len(report.completed_pkgs) == 0:
        # Transaction never mutated dpkg state -> clear blocking journal and notify
        clear_pending_journal(journal_path)
        report.cleared = True
        report.summary_message = f"Cleared interrupted batch ({len(report.unchanged_pkgs)} unchanged)."
    else:
        # Partial completion: keep remaining_actions available for re-queueing and clear stale lock
        clear_pending_journal(journal_path)
        report.cleared = True
        report.summary_message = (
            f"Partial batch recovered: {len(report.completed_pkgs)} done, {len(report.remaining_actions)} re-queued."
        )

    return report
