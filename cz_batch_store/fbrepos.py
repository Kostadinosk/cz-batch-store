# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Konstantinos Kourtis
"""Repository screens for the 320x170 app: list, add, remove."""

from __future__ import annotations

import os
import textwrap
import threading
from typing import Callable

from . import repos
from .models import ProgressUpdate, SourceMode
from .repo import add_repository

FIELDS = ("Name", "Address", "Key", "Suite", "Component")
MODES = ("REPOS", "REPOADD", "REPOUNSIGNED", "REPODEL")


class RepoScreens:
    """Mixed into the framebuffer app, which owns the canvas, sudo prompt and worker thread."""

    def open_repos(self) -> None:
        self.mode, self.repo_cursor, self.repo_message = "REPOS", 0, ""

    def _new_form(self) -> None:
        self.repo_form = {"Name": "", "Address": "https://", "Key": "", "Suite": "stable", "Component": "main"}
        self.repo_field, self.repo_message, self.mode = 0, "", "REPOADD"

    def _form_repo(self, key: str, trusted: bool) -> repos.Repo:
        f = self.repo_form
        return repos.Repo(f["Name"], f["Address"].rstrip("/"), f["Suite"], f["Component"], key, trusted)

    def handle_repo_key(self, key: str) -> None:
        if self.mode == "REPOS":
            items = repos.load_repos()
            if key in ("ESC", "q", "4"):
                self.mode = "LIST"
            elif key in ("UP", "k", "p"):
                self.repo_cursor = max(0, self.repo_cursor - 1)
            elif key in ("DOWN", "j", "n"):
                self.repo_cursor = min(max(0, len(items) - 1), self.repo_cursor + 1)
            elif key == "a":
                self._new_form()
            elif key in ("d", "BACKSPACE") and items:
                self.repo_doomed = items[min(self.repo_cursor, len(items) - 1)].name
                self.mode = "REPODEL"
        elif self.mode == "REPODEL":
            if key == "y":
                name = self.repo_doomed
                self._ask_then_run(lambda: (repos.remove_repo(name), (True, f"Removed {name}"))[1], back="REPOS")
            elif key in ("ESC", "n", "q", "4"):
                self.mode = "REPOS"
        elif self.mode == "REPOUNSIGNED":
            if key == "y":
                self._submit("", trusted=True)
            elif key in ("ESC", "n"):
                self.mode = "REPOADD"
        else:
            self._edit_form(key)

    def _edit_form(self, key: str) -> None:
        from .fbui import apply_shift

        field = FIELDS[self.repo_field]
        if key == "ESC":
            self.mode, self.repo_message = "REPOS", ""
        elif key == "UP":
            self.repo_field = (self.repo_field - 1) % len(FIELDS)
        elif key in ("DOWN", "TAB"):
            self.repo_field = (self.repo_field + 1) % len(FIELDS)
        elif key == "BACKSPACE":
            self.repo_form[field] = self.repo_form[field][:-1]
        elif key == "ENTER" and self.repo_field < len(FIELDS) - 1:
            self.repo_field += 1
        elif key == "ENTER":
            source = self.repo_form["Key"].strip()
            try:
                repos.validate(self._form_repo("", trusted=True))
            except ValueError as exc:
                self.repo_message = str(exc)
                return
            if source:
                self._submit(source, trusted=False)
            else:
                self.mode = "REPOUNSIGNED"
        elif key == "SPACE":
            self.repo_form[field] += " "
        elif len(key) == 1:
            self.repo_form[field] += apply_shift(key, self.shift_held)

    def _submit(self, key_source: str, trusted: bool) -> None:
        def job() -> tuple[bool, str]:
            key = repos.read_key(os.path.expanduser(key_source)) if key_source else ""
            added = self._form_repo(key, trusted)
            ok, message = add_repository(added)
            return ok, f"Added {added.name}" if ok else f"Not added: {message.split(' | ')[-1]}"

        self._ask_then_run(job, back="REPOADD")

    def _ask_then_run(self, job: Callable[[], tuple], back: str) -> None:
        """Run a change to apt's settings, asking for the sudo password first if it needs one."""
        self.repo_job, self.repo_back = job, back
        if self.demo_mode or self.dry_run:
            self.mode, self.repo_message = "REPOS", "Demo/dry run: nothing changed"
        elif self._needs_sudo_auth():
            self.auth_next_action, self.auth_password, self.auth_error = "REPO", "", ""
            self.mode = "AUTH"
        else:
            self._start_repo_worker()

    def _start_repo_worker(self) -> None:
        job, back = self.repo_job, self.repo_back
        self.mode = "PROGRESS"
        self.cancel_event.clear()
        with self._state_lock:
            self.progress = ProgressUpdate(20.0, "Updating repositories...")

        def work() -> None:
            try:
                ok, message = job()
            except Exception as exc:  # noqa: BLE001 - must leave the progress page
                ok, message = False, str(exc)
            with self._state_lock:
                if ok:
                    self.reload_catalog()
                    if self.source_mode != SourceMode.APT:
                        message += " (its apps show in APT mode, key m)"
                self.repo_message = message
                self.repo_cursor = 0
                self.mode = "REPOS" if ok else back
                self._dirty = True

        self._worker_thread = threading.Thread(target=work, daemon=True)
        self._worker_thread.start()

    def render_repos(self, c):
        from . import fbui as ui

        c.clear(ui.COL_BG)
        c.fill_rect(0, 0, ui.FB_WIDTH, 16, ui.COL_HEADER)
        c.draw_text(4, 4, "Add repository" if self.mode in ("REPOADD", "REPOUNSIGNED") else "Repositories", ui.COL_HEADER_TEXT)
        c.fill_rect(0, 154, ui.FB_WIDTH, 16, ui.COL_BAR)
        message_y = 122
        if self.mode == "REPOADD":
            for i, name in enumerate(FIELDS):
                y = 22 + i * 17
                if i == self.repo_field:
                    c.fill_rect(0, y - 3, ui.FB_WIDTH, 15, ui.COL_ROW_SEL)
                value = self.repo_form[name] + ("_" if i == self.repo_field else "")
                c.draw_text(4, y, name, ui.COL_DIM)
                c.draw_text(64, y, value[-41:], ui.COL_TEXT, max_chars=41)
            message_y = 108
            if not self.repo_message:
                hint = "Key: https link or file path. Empty = unsigned." if self.repo_field == 2 else "Only add repositories you trust."
                c.draw_text(4, 112, hint, ui.COL_DIM, max_chars=52)
            footer = "ENTER:Next/Add  Up/Dn/TAB:Field  ESC:Back"
        elif self.mode == "REPOUNSIGNED":
            lines = ("No key: signatures will NOT be checked.", "Whoever controls that server, or the",
                     "connection to it, can run anything as root.", "", self.repo_form["Address"][-50:])
            for i, line in enumerate(lines):
                c.draw_text(8, 30 + i * 15, line, ui.COL_YELLOW if i < 3 else ui.COL_TEXT, max_chars=50)
            footer = "y:Add it anyway  n/ESC:Back"
        else:
            items = repos.load_repos()
            if not items:
                c.draw_text(8, 30, "No repositories added. The official Store", ui.COL_DIM, max_chars=50)
                c.draw_text(8, 44, "is always there.", ui.COL_DIM)
            top = max(0, self.repo_cursor - 2)
            for i, r in enumerate(items[top : top + 3]):
                y = 22 + i * 30
                if top + i == self.repo_cursor:
                    c.fill_rect(0, y - 3, ui.FB_WIDTH, 28, ui.COL_ROW_SEL)
                c.draw_text(8, y, f"{r.name}  {'UNSIGNED' if r.trusted else 'signed'}", ui.COL_YELLOW if r.trusted else ui.COL_TEXT, max_chars=50)
                c.draw_text(8, y + 12, r.url, ui.COL_DIM, max_chars=50)
            footer = "a:Add  d:Remove  j/k:Move  ESC:Back"
            if self.mode == "REPODEL":
                c.draw_text(8, 112, f"Remove {self.repo_doomed}? Its apps stay installed.", ui.COL_RED, max_chars=50)
                footer = "y:Remove  n/ESC:Keep"
        if self.repo_message and self.mode in ("REPOS", "REPOADD"):
            for i, line in enumerate(textwrap.wrap(self.repo_message, 50)[:3]):
                c.draw_text(4, message_y + i * 11, line, ui.COL_YELLOW)
        c.draw_text(4, 158, footer, ui.COL_CYAN, max_chars=52)
        return c
