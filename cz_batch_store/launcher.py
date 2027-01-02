# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2027 Konstantinos Kourtis
"""Keep the launcher from being restarted while a batch runs.

We are a child of APPLaunch, and many Store apps restart it when they are installed. That
would kill us, and apt with us, halfway through the batch. New apps still appear without the
restart, because the launcher rescans its applications folder.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from .config import privilege_prefix

UNIT = "APPLaunch.service"
_DROPIN = f"{UNIT}.d/50-cz-batch-store.conf"
_TEXT = "[Unit]\nRefuseManualStop=yes\n"
_SYSTEM_UNITS = (Path("/usr/lib/systemd/system") / UNIT, Path("/etc/systemd/system") / UNIT)
_SYSTEM_DROPIN = Path("/run/systemd/system") / _DROPIN


def _run(cmd: list[str], text: str = "") -> None:
    try:
        subprocess.run(cmd, input=text, text=True, capture_output=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        pass  # no systemd here: there is no launcher service to protect


class LauncherGuard:
    """Both drop-ins live in memory-backed folders, so a reboot clears them in any case."""

    def __enter__(self) -> "LauncherGuard":
        # APPLaunch is normally a user service.
        runtime = os.environ.get("XDG_RUNTIME_DIR")
        self._user = Path(runtime) / "systemd/user" / _DROPIN if runtime else None
        if self._user:
            try:
                self._user.parent.mkdir(parents=True, exist_ok=True)
                self._user.write_text(_TEXT)
                _run(["systemctl", "--user", "daemon-reload"])
            except OSError:
                self._user = None
        self._system = any(p.exists() for p in _SYSTEM_UNITS)
        if self._system:
            sudo = privilege_prefix()
            _run([*sudo, "mkdir", "-p", str(_SYSTEM_DROPIN.parent)])
            _run([*sudo, "tee", str(_SYSTEM_DROPIN)], _TEXT)
            _run([*sudo, "systemctl", "daemon-reload"])
        return self

    def __exit__(self, *exc: object) -> None:
        if self._user:
            self._user.unlink(missing_ok=True)
            _run(["systemctl", "--user", "daemon-reload"])
        if self._system:
            sudo = privilege_prefix()
            _run([*sudo, "rm", "-f", str(_SYSTEM_DROPIN)])
            _run([*sudo, "systemctl", "daemon-reload"])
