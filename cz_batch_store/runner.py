# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Konstantinos Kourtis
"""Batch APT & Registry transaction runner with APT lock check, progress, cancel, auto-clean, and fallback."""

from __future__ import annotations

import errno
import fcntl
import os
import select
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, List, Mapping, Optional, Sequence

from . import config
from .config import APT_ENV, APT_LOCK_FILES, privilege_prefix
from .models import (
    BatchAction,
    PackageOpOutcome,
    ProgressUpdate,
    SourceMode,
    StorePackage,
    TransactionSummary,
)
from .dpkg_state import get_half_configured
from .journal import batch_lock, finish_pending_journal, write_pending_journal
from .launcher import LauncherGuard
from .registry import download_package_deb

LogCallback = Callable[[str], None]
ProgressCallback = Callable[[ProgressUpdate], None]
CommandRunner = Callable[
    [Sequence[str], Optional[LogCallback], Optional[ProgressCallback], Optional[threading.Event]],
    tuple[int, List[str], bool],
]


def is_apt_lock_held(lock_paths: Sequence[Path] = APT_LOCK_FILES) -> Optional[Path]:
    """Return the first lock file currently held by another process, or None if free."""
    for path in lock_paths:
        if not path.exists():
            continue
        fd = -1
        try:
            fd = os.open(str(path), os.O_RDWR)
            # dpkg and apt take fcntl() record locks, which flock() does not see.
            fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.lockf(fd, fcntl.LOCK_UN)
        except OSError as exc:
            if fd >= 0 and exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                return path
            # Couldn't even open it (non-root): unknown. apt's DPkg::Lock::Timeout does the waiting.
            continue
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
    return None


def wait_for_apt_lock(
    *,
    lock_paths: Sequence[Path] = APT_LOCK_FILES,
    timeout: float = 30.0,
    poll_interval: float = 0.5,
    log: Optional[LogCallback] = None,
    progress: Optional[ProgressCallback] = None,
    cancel_event: Optional[threading.Event] = None,
) -> tuple[bool, str]:
    """Wait until APT/dpkg locks are free or timeout/cancellation occurs."""
    start = time.monotonic()
    warned = False
    while True:
        held = is_apt_lock_held(lock_paths)
        if held is None:
            return True, "APT lock free"
        if cancel_event is not None and cancel_event.is_set():
            return False, "Cancelled while waiting for APT lock"
        elapsed = time.monotonic() - start
        if elapsed >= timeout:
            return False, f"APT lock still held ({held.name}) after {int(timeout)}s"
        if not warned:
            warned = True
            if log:
                log(f"APT busy ({held.name} locked). Waiting for other package manager...")
        if progress:
            progress(ProgressUpdate(2.0, f"Waiting for APT lock ({int(elapsed)}s)..."))
        time.sleep(poll_interval)


def parse_apt_status_line(line: str) -> Optional[ProgressUpdate]:
    """Parse an APT::Status-Fd line (e.g. 'pmstatus:pkg:42.50:Unpacking pkg')."""
    parts = line.strip().split(":", 3)
    if len(parts) < 4:
        return None
    kind, pkg, pct_str, msg = parts[0], parts[1], parts[2], parts[3].strip()
    if kind not in ("dlstatus", "pmstatus"):
        return None
    try:
        pct = max(0.0, min(100.0, float(pct_str)))
    except ValueError:
        pct = 0.0
    phase = msg or ("Downloading" if kind == "dlstatus" else "Installing")
    return ProgressUpdate(percent=pct, phase=phase, package=pkg, raw_line=line.strip())


_DPKG_OUTPUT = ("pmstatus:", "Unpacking ", "Setting up ", "Removing ")


class SudoKeepAlive:
    """Refresh the sudo ticket while a batch runs, so later steps don't need a password."""

    def __init__(self, interval: float = 60.0) -> None:
        self._interval = interval
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def __enter__(self) -> "SudoKeepAlive":
        if not config.is_root() and shutil.which("sudo"):
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()
        return self

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            subprocess.run(["sudo", "-n", "-v"], stdin=subprocess.DEVNULL, capture_output=True, check=False)

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join()


def default_command_runner(
    cmd: Sequence[str],
    log: Optional[LogCallback] = None,
    progress: Optional[ProgressCallback] = None,
    cancel_event: Optional[threading.Event] = None,
) -> tuple[int, List[str], bool]:
    """Run an APT command non-interactively, with progress and cancellation.

    Cancelling stops a command only while nothing has been unpacked or removed yet.
    """
    env = dict(os.environ, **dict(item.split("=", 1) for item in APT_ENV))
    cmd_list = list(cmd)
    apt_idx = next((i for i, c in enumerate(cmd_list) if os.path.basename(c) == "apt-get"), None)
    if apt_idx is not None and "--simulate" not in cmd_list and "clean" not in cmd_list:
        # sudo closes extra descriptors, so open one after it. It must not be fd 1 itself: apt
        # marks the status fd close-on-exec, which would take stdout away from setup scripts.
        cmd_list[apt_idx : apt_idx + 1] = ["sh", "-c", 'exec "$0" -o APT::Status-Fd=3 "$@" 3>&1', cmd_list[apt_idx]]

    lines: List[str] = []
    cancelled = False
    dpkg_started = bool({"dpkg", "clean"} & set(cmd_list))

    try:
        proc = subprocess.Popen(
            cmd_list,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
            preexec_fn=os.setpgrp,  # so Ctrl+C reaches us and not dpkg
        )
        assert proc.stdout is not None
        out_fd = proc.stdout.fileno()
        buffer = b""

        while True:
            # Read whatever is waiting first: it may be the line saying dpkg has started.
            pending = select.select([out_fd], [], [], 0)[0]
            if cancel_event is not None and cancel_event.is_set() and not dpkg_started and not pending:
                cancelled = True
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3)
                break

            if not select.select([out_fd], [], [], 0.15)[0]:
                continue
            chunk = os.read(out_fd, 4096)
            if not chunk:
                break
            buffer += chunk
            while b"\n" in buffer:
                raw_line, buffer = buffer.split(b"\n", 1)
                text = raw_line.decode("utf-8", errors="replace").rstrip("\r")
                if text.startswith(_DPKG_OUTPUT):
                    dpkg_started = True
                if text.startswith(("dlstatus:", "pmstatus:")):
                    upd = parse_apt_status_line(text)
                    if upd and progress:
                        progress(upd)
                    continue
                lines.append(text)
                if log:
                    log(text)

        proc.stdout.close()
        return proc.wait(), lines, cancelled
    except (OSError, subprocess.SubprocessError) as exc:
        msg = f"Command error: {exc}"
        lines.append(msg)
        if log:
            log(msg)
        return 1, lines, cancelled


def crashed_summary(selections: Mapping[str, BatchAction], exc: BaseException) -> TransactionSummary:
    """A summary for a batch whose worker raised, so the UI never waits for one that won't come."""
    msg = f"Internal error: {type(exc).__name__}: {exc}"
    return TransactionSummary(
        outcomes=[PackageOpOutcome(n, a, False, msg) for n, a in sorted(selections.items())], log_lines=[f"E: {msg}"]
    )


def _extract_error_summary(lines: Sequence[str], rc: int) -> str:
    for line in reversed(lines):
        stripped = line.strip()
        if stripped.startswith(("E:", "dpkg: error", "Err:")):
            return stripped[:120]
    for line in reversed(lines):
        if line.strip():
            return line.strip()[:120]
    return f"exit code {rc}"


def _build_apt_cmd(action: BatchAction, targets: Sequence[str], dry_run: bool = False) -> List[str]:
    prefix = [] if dry_run else privilege_prefix()
    base = [
        *prefix,
        *([] if dry_run else ["env", *APT_ENV]),
        "apt-get",
        "-y",
        "-o=DPkg::Lock::Timeout=120",
        "-o=Dpkg::Use-Pty=0",
        "-o=Dpkg::Options::=--force-confdef",
        "-o=Dpkg::Options::=--force-confold",
    ]
    if dry_run:
        base.append("--simulate")

    if action == BatchAction.INSTALL:
        return [*base, "install", "--no-install-recommends", *targets]
    if action == BatchAction.UPGRADE:
        if any(t.endswith(".deb") for t in targets):
            return [*base, "install", "--no-install-recommends", *targets]
        return [*base, "install", "--only-upgrade", *targets]
    return [*base, "remove", *targets]


def execute_batch(
    selections: Mapping[str, BatchAction],
    *,
    packages_by_name: Optional[Mapping[str, StorePackage]] = None,
    source_mode: SourceMode = SourceMode.APT,
    dry_run: bool = False,
    auto_clean: bool = True,
    log: Optional[LogCallback] = None,
    progress: Optional[ProgressCallback] = None,
    cancel_event: Optional[threading.Event] = None,
    journal_path: Optional[Path] = None,
    cmd_runner: CommandRunner = default_command_runner,
    allowed_removals: Optional[set[str]] = None,
) -> TransactionSummary:
    """Run a batch. Nothing is removed beyond the selected removals and `allowed_removals`."""
    if dry_run:
        return _execute_batch(
            selections, packages_by_name, source_mode, dry_run, auto_clean, log, progress,
            cancel_event, journal_path, cmd_runner, allowed_removals,
        )
    with batch_lock(journal_path) as idle:
        if not idle:
            summary = TransactionSummary()
            msg = "Another cz-batch-store batch is running"
            summary.log_lines.append(f"E: {msg}")
            if log:
                log(f"E: {msg}")
            summary.outcomes = [PackageOpOutcome(n, a, False, msg) for n, a in sorted(selections.items())]
            return summary
        with SudoKeepAlive(), LauncherGuard():
            return _execute_batch(
                selections, packages_by_name, source_mode, dry_run, auto_clean, log, progress,
                cancel_event, journal_path, cmd_runner, allowed_removals,
            )


def _execute_batch(
    selections: Mapping[str, BatchAction],
    packages_by_name: Optional[Mapping[str, StorePackage]],
    source_mode: SourceMode,
    dry_run: bool,
    auto_clean: bool,
    log: Optional[LogCallback],
    progress: Optional[ProgressCallback],
    cancel_event: Optional[threading.Event],
    journal_path: Optional[Path],
    cmd_runner: CommandRunner,
    allowed_removals: Optional[set[str]],
) -> TransactionSummary:
    summary = TransactionSummary()

    def _emit(msg: str) -> None:
        summary.log_lines.append(msg)
        if log:
            log(msg)

    def _prog(pct: float, phase: str, pkg: str = "") -> None:
        if progress:
            progress(ProgressUpdate(percent=pct, phase=phase, package=pkg))

    def _repair_dpkg() -> None:
        if dry_run:
            return
        _emit("Running dpkg --configure -a recovery...")
        _prog(95.0, "Repairing dpkg state...")
        cmd_runner([*privilege_prefix(), "env", *APT_ENV, "dpkg", "--configure", "-a"], _emit, None, None)

    removable = {n for n, a in selections.items() if a == BatchAction.REMOVE} | set(allowed_removals or ())

    def _run_guarded(action: BatchAction, targets: Sequence[str]) -> tuple[int, List[str], bool]:
        """Simulate first, and refuse a command that would remove anything not approved."""
        cmd = _build_apt_cmd(action, targets, dry_run=dry_run)
        if not dry_run:
            rc, lines, stopped = cmd_runner(_build_apt_cmd(action, targets, dry_run=True), None, None, cancel_event)
            if stopped or rc != 0:
                for line in lines:
                    _emit(line)
                return rc, lines, stopped
            extra = sorted({ln.split()[1] for ln in lines if ln.startswith(("Remv ", "Purg "))} - removable)
            if extra:
                msg = f"E: Refused, would also remove: {', '.join(extra)}"
                _emit(msg)
                return 100, [msg], False
        return cmd_runner(cmd, _emit, progress, cancel_event)

    # Pre-check APT lock so concurrent Store/unattended-upgrades don't trigger false fallback
    if not dry_run and cmd_runner is default_command_runner:
        lock_ok, lock_msg = wait_for_apt_lock(log=_emit, progress=progress, cancel_event=cancel_event)
        if not lock_ok:
            summary.cancelled = cancel_event is not None and cancel_event.is_set()
            _emit(f"E: {lock_msg}")
            for name, act in sorted(selections.items()):
                summary.outcomes.append(PackageOpOutcome(name, act, False, lock_msg))
            return summary

    temp_deb_dir: Optional[Path] = None
    downloaded_debs: dict[str, Path] = {}
    journal_written = False

    if not dry_run and cmd_runner is default_command_runner and get_half_configured():
        _repair_dpkg()

    if not dry_run and selections:
        try:
            write_pending_journal(selections, packages_by_name, journal_path=journal_path)
            journal_written = True
        except OSError:
            pass

    try:
        if source_mode in (SourceMode.REGISTRY_GLOBAL, SourceMode.REGISTRY_CN) and packages_by_name and not dry_run:
            need_dl = sorted(
                name
                for name, act in selections.items()
                if act in (BatchAction.INSTALL, BatchAction.UPGRADE)
                and name in packages_by_name
                and packages_by_name[name].download_url
            )
            if need_dl:
                temp_deb_dir = Path(tempfile.mkdtemp(prefix="cz_batch_debs_"))
                for idx, name in enumerate(need_dl, start=1):
                    if cancel_event is not None and cancel_event.is_set():
                        summary.cancelled = True
                        _emit("Cancelled during download.")
                        if journal_written:
                            finish_pending_journal(list(selections), journal_path)
                        return summary
                    _prog((idx - 1) / len(need_dl) * 35.0, f"Downloading {name} ({idx}/{len(need_dl)})", name)
                    deb_path, msg = download_package_deb(packages_by_name[name], temp_deb_dir, log=_emit)
                    if deb_path is not None:
                        downloaded_debs[name] = deb_path
                    else:
                        summary.outcomes.append(
                            PackageOpOutcome(package=name, action=selections[name], success=False, message=msg)
                        )

        ordered_actions = [BatchAction.REMOVE, BatchAction.UPGRADE, BatchAction.INSTALL]
        already_failed = {o.package for o in summary.outcomes if not o.success}
        did_install_or_upgrade = False

        for action in ordered_actions:
            pkgs = sorted(
                name for name, act in selections.items() if act == action and name not in already_failed
            )
            if not pkgs:
                continue

            if cancel_event is not None and cancel_event.is_set():
                summary.cancelled = True
                _emit("Transaction cancelled before starting next phase.")
                break

            label = action.value.upper()
            targets = [str(downloaded_debs[p]) if p in downloaded_debs else p for p in pkgs]
            _emit(f"=== Batch {label} ({len(pkgs)}): {', '.join(pkgs)} ===")
            _prog(5.0, f"Batch {label} ({len(pkgs)} apps)")
            rc, out_lines, was_cancelled = _run_guarded(action, targets)

            if was_cancelled:
                summary.cancelled = True
                _emit(f"! Batch {label} cancelled by user.")
                _repair_dpkg()
                for pkg in pkgs:
                    summary.outcomes.append(
                        PackageOpOutcome(package=pkg, action=action, success=False, message="Cancelled")
                    )
                break

            if rc == 0:
                if action in (BatchAction.INSTALL, BatchAction.UPGRADE):
                    did_install_or_upgrade = True
                for pkg in pkgs:
                    summary.outcomes.append(
                        PackageOpOutcome(package=pkg, action=action, success=True, message="OK")
                    )
                continue

            if len(pkgs) == 1:
                err = _extract_error_summary(out_lines, rc)
                summary.outcomes.append(
                    PackageOpOutcome(package=pkgs[0], action=action, success=False, message=err)
                )
                continue

            summary.used_fallback = True
            _emit(f"! Batch {label} failed (rc={rc}). Falling back to 1-by-1 mode...")
            _repair_dpkg()

            for idx, pkg in enumerate(pkgs, start=1):
                if cancel_event is not None and cancel_event.is_set():
                    summary.cancelled = True
                    _emit("Fallback cancelled by user.")
                    _repair_dpkg()
                    break
                target = str(downloaded_debs[pkg]) if pkg in downloaded_debs else pkg
                _emit(f"--- [{idx}/{len(pkgs)}] {label} {pkg} ---")
                _prog((idx - 1) / len(pkgs) * 100.0, f"[{idx}/{len(pkgs)}] {label} {pkg}", pkg)
                s_rc, s_lines, s_cancelled = _run_guarded(action, [target])
                if s_cancelled:
                    summary.cancelled = True
                    _repair_dpkg()
                    summary.outcomes.append(
                        PackageOpOutcome(package=pkg, action=action, success=False, message="Cancelled")
                    )
                    break
                if s_rc == 0:
                    if action in (BatchAction.INSTALL, BatchAction.UPGRADE):
                        did_install_or_upgrade = True
                    summary.outcomes.append(
                        PackageOpOutcome(package=pkg, action=action, success=True, message="OK (fallback)")
                    )
                else:
                    err = _extract_error_summary(s_lines, s_rc)
                    summary.outcomes.append(
                        PackageOpOutcome(package=pkg, action=action, success=False, message=err)
                    )

        if auto_clean and did_install_or_upgrade and not dry_run and not summary.cancelled:
            _prog(98.0, "Cleaning APT cache...")
            _emit("Running apt-get clean to reclaim MicroSD space...")
            c_rc, _, _ = cmd_runner([*privilege_prefix(), "apt-get", "clean"], _emit, None, None)
            summary.cleaned_cache = c_rc == 0

        _prog(100.0, "Done" if not summary.cancelled else "Cancelled")
        # Only reached when every outcome was reported; a crash keeps the journal.
        if journal_written:
            finish_pending_journal(list(selections), journal_path)
        return summary
    finally:
        if temp_deb_dir is not None:
            shutil.rmtree(temp_deb_dir, ignore_errors=True)
