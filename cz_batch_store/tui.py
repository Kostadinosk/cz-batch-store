# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Konstantinos Kourtis
"""Compact, ergonomic 46-key curses TUI sized for the M5Stack Cardputer Zero (320x170)."""

from __future__ import annotations

import curses
import signal
import subprocess
import threading
import time
from typing import Dict, List, Optional

from . import __version__
from .config import (
    APP_TITLE,
    DEFAULT_EXPORT_PATH,
    LEGACY_EXPORT_PATH,
    MIN_FREE_BYTES_AFTER_INSTALL,
    has_passwordless_sudo,
    is_root,
)
from .disk import estimate_batch_disk_check, format_bytes
from .dpkg_state import annotate_package_states
from .models import (
    BatchAction,
    PackageState,
    ProgressUpdate,
    SourceMode,
    StorePackage,
    TransactionSummary,
)
from .profiles import export_installed_store_apps, plan_import_selections
from .journal import reconcile_pending_journal
from .registry import annotate_share_codes, load_cached_registry, resolve_share_codes, sync_registry, sync_share_codes
from .repo import load_demo_packages, load_store_packages, sync_store_repo
from .runner import crashed_summary, execute_batch

FILTERS = ("ALL", "AVAIL", "UPG", "INST", "QUEUE")
SOURCES = (SourceMode.APT, SourceMode.REGISTRY_GLOBAL, SourceMode.REGISTRY_CN)


def _safe_addstr(win: "curses._CursesWindow", y: int, x: int, text: str, attr: int = 0) -> None:
    max_y, max_x = win.getmaxyx()
    if y < 0 or y >= max_y or x >= max_x:
        return
    avail = max_x - x - (1 if y == max_y - 1 else 0)
    if avail <= 0:
        return
    try:
        win.addstr(y, x, text[:avail], attr)
    except curses.error:
        pass


def _truncate(text: str, width: int) -> str:
    if width <= 0:
        return ""
    if len(text) <= width:
        return text
    if width <= 2:
        return text[:width]
    return text[: width - 1] + "~"


def _action_marker(action: Optional[BatchAction]) -> str:
    if action == BatchAction.INSTALL:
        return "[+]"
    if action == BatchAction.UPGRADE:
        return "[^]"
    if action == BatchAction.REMOVE:
        return "[-]"
    return "[ ]"


def _state_badge(state: PackageState) -> str:
    if state == PackageState.UPGRADABLE:
        return "UPG"
    if state == PackageState.INSTALLED:
        return "INS"
    return "NEW"


def format_progress_bar(percent: float, width: int) -> str:
    """Render an ASCII progress bar `[####----] 45%` fitting strictly within `width`."""
    pct = max(0.0, min(100.0, percent))
    pct_str = f" {int(round(pct)):3d}%"
    bar_inner = max(4, width - len(pct_str) - 2)
    filled = int(round(bar_inner * pct / 100.0))
    return "[" + ("#" * filled) + ("-" * (bar_inner - filled)) + "]" + pct_str


def format_package_row(pkg: StorePackage, action: Optional[BatchAction], width: int) -> str:
    """Format a single package list row cleanly for widths from 32 to 120+ columns."""
    mark = _action_marker(action)
    badge = _state_badge(pkg.state)

    if width < 40:
        name_w = max(8, width - 9)
        return f"{mark} {_truncate(pkg.name, name_w):<{name_w}} {badge}"

    if width < 60:
        ver_w = 8
        name_w = max(10, width - (4 + 1 + ver_w + 1 + 3 + 1))
        ver = _truncate(pkg.version, ver_w)
        return f"{mark} {_truncate(pkg.name, name_w):<{name_w}} {ver:<{ver_w}} {badge}"

    size_str = format_bytes(pkg.estimated_install_bytes)
    name_w = min(24, max(14, width // 4))
    ver_w = 12
    fixed = 4 + name_w + 1 + ver_w + 1 + 6 + 1 + 3 + 2
    desc_w = max(0, width - fixed)
    line = (
        f"{mark} {_truncate(pkg.name, name_w):<{name_w}} "
        f"{_truncate(pkg.display_version, ver_w):<{ver_w}} {size_str:>6} {badge}"
    )
    if desc_w > 4:
        line += "  " + _truncate(pkg.summary, desc_w)
    return line


class BatchStoreTUI:
    """Interactive ergonomic keyboard-driven TUI for cz-batch-store."""

    def __init__(
        self,
        *,
        demo_mode: bool = False,
        dry_run: bool = False,
        source_mode: SourceMode = SourceMode.APT,
        auto_clean: bool = True,
    ) -> None:
        self.demo_mode = demo_mode
        self.dry_run = dry_run
        self.source_mode = source_mode
        self.auto_clean = auto_clean
        self.packages: List[StorePackage] = []
        self.packages_by_name: Dict[str, StorePackage] = {}
        self.selections: Dict[str, BatchAction] = {}
        self.filter_idx: int = 0
        self.categories: List[str] = ["ALL"]
        self.category_idx: int = 0
        self.search_query: str = ""
        self.searching: bool = False
        self.cursor: int = 0
        self.scroll_offset: int = 0
        self.status_msg: str = ""

    def reload_catalog(self) -> None:
        if self.demo_mode:
            pkgs = load_demo_packages()
            fake_installed = {
                "cz-gpio-monitor": ("2.0.0", 250),
                "cz-retro-term": ("1.2.0", 1540),
                "cz-note-pad": ("0.8.1", 310),
            }
            self.packages = annotate_package_states(pkgs, installed_map=fake_installed)
        elif self.source_mode == SourceMode.APT:
            packages = load_store_packages()
            annotate_share_codes(packages)
            self.packages = annotate_package_states(packages)
        else:
            self.packages = annotate_package_states(load_cached_registry(self.source_mode))

        self.packages_by_name = {p.name: p for p in self.packages}
        self.selections = {k: v for k, v in self.selections.items() if k in self.packages_by_name}
        cats = sorted({p.effective_category for p in self.packages if p.effective_category})
        self.categories = ["ALL", *cats]
        self.category_idx = 0

        if not self.packages:
            self.status_msg = f"No {self.source_mode.value} index. Press 's' to sync."
        else:
            upg_count = sum(1 for p in self.packages if p.state == PackageState.UPGRADABLE)
            inst_count = sum(1 for p in self.packages if p.state == PackageState.INSTALLED)
            self.status_msg = f"{len(self.packages)} apps | {inst_count} ins | {upg_count} upg"

    def filtered_packages(self) -> List[StorePackage]:
        flt = FILTERS[self.filter_idx]
        cat = self.categories[self.category_idx] if self.category_idx < len(self.categories) else "ALL"
        q = self.search_query.strip().lower()
        out: List[StorePackage] = []
        for pkg in self.packages:
            if flt == "AVAIL" and pkg.state != PackageState.AVAILABLE:
                continue
            if flt == "UPG" and pkg.state != PackageState.UPGRADABLE:
                continue
            if flt == "INST" and pkg.state not in (PackageState.INSTALLED, PackageState.UPGRADABLE):
                continue
            if flt == "QUEUE" and pkg.name not in self.selections:
                continue
            if cat != "ALL" and pkg.effective_category != cat:
                continue
            if q and (q not in pkg.name.lower() and q not in pkg.summary.lower()):
                continue
            out.append(pkg)
        return out

    def toggle_selection(self, pkg: StorePackage) -> None:
        cur = self.selections.get(pkg.name)
        if pkg.state == PackageState.AVAILABLE:
            if cur is None:
                self.selections[pkg.name] = BatchAction.INSTALL
            else:
                self.selections.pop(pkg.name, None)
        elif pkg.state == PackageState.INSTALLED:
            if cur is None:
                self.selections[pkg.name] = BatchAction.REMOVE
            else:
                self.selections.pop(pkg.name, None)
        elif pkg.state == PackageState.UPGRADABLE:
            if cur is None:
                self.selections[pkg.name] = BatchAction.UPGRADE
            elif cur == BatchAction.UPGRADE:
                self.selections[pkg.name] = BatchAction.REMOVE
            else:
                self.selections.pop(pkg.name, None)

    def mark_all_upgrades(self) -> int:
        count = 0
        for pkg in self.packages:
            if pkg.state == PackageState.UPGRADABLE:
                self.selections[pkg.name] = BatchAction.UPGRADE
                count += 1
        return count

    def mark_all_visible_available(self) -> int:
        count = 0
        for pkg in self.filtered_packages():
            if pkg.state == PackageState.AVAILABLE:
                self.selections[pkg.name] = BatchAction.INSTALL
                count += 1
        return count

    def _init_colors(self) -> None:
        if not curses.has_colors():
            return
        curses.start_color()
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_BLACK, curses.COLOR_CYAN)
        curses.init_pair(2, curses.COLOR_GREEN, -1)
        curses.init_pair(3, curses.COLOR_YELLOW, -1)
        curses.init_pair(4, curses.COLOR_RED, -1)
        curses.init_pair(5, curses.COLOR_BLACK, curses.COLOR_YELLOW)
        curses.init_pair(6, curses.COLOR_CYAN, -1)

    def _draw_main(self, stdscr: "curses._CursesWindow", visible: List[StorePackage]) -> None:
        stdscr.erase()
        max_y, max_x = stdscr.getmaxyx()

        if not visible:
            self.cursor = 0
            self.scroll_offset = 0
        else:
            self.cursor = max(0, min(self.cursor, len(visible) - 1))

        list_top = 2
        footer_rows = 3 if max_y >= 10 else 2
        list_height = max(1, max_y - list_top - footer_rows)

        if self.cursor < self.scroll_offset:
            self.scroll_offset = self.cursor
        elif self.cursor >= self.scroll_offset + list_height:
            self.scroll_offset = self.cursor - list_height + 1

        disk_check = estimate_batch_disk_check(self.selections, self.packages_by_name, use_apt_simulate=False)
        free_str = format_bytes(disk_check.free_bytes)
        src_short = "APT" if self.source_mode == SourceMode.APT else ("GLB" if self.source_mode == SourceMode.REGISTRY_GLOBAL else "CN")

        header_attr = curses.color_pair(5) | curses.A_BOLD if disk_check.low_space_warning else curses.color_pair(1) | curses.A_BOLD
        mode_tag = " [DEMO]" if self.demo_mode else (" [DRY]" if self.dry_run else "")
        disk_tag = f"LOW:{format_bytes(disk_check.projected_free_bytes)}" if disk_check.low_space_warning else f"{free_str}"
        header_left = f" {APP_TITLE}{mode_tag}"
        header_right = f"{src_short} {disk_tag} Q:{len(self.selections)} "
        pad = max(1, max_x - len(header_left) - len(header_right))
        _safe_addstr(stdscr, 0, 0, (header_left + (" " * pad) + header_right).ljust(max_x), header_attr)

        flt = FILTERS[self.filter_idx]
        cat = self.categories[self.category_idx]
        if self.searching:
            _safe_addstr(stdscr, 1, 0, f"/{self.search_query}_ (Enter:OK Esc:Clr)", curses.color_pair(3) | curses.A_BOLD)
        else:
            q_part = f" /{self.search_query}" if self.search_query else ""
            bar = f"[{flt} / {cat}] {len(visible)}/{len(self.packages)}{q_part}"
            if self.status_msg and len(bar) + 3 < max_x:
                bar += " | " + _truncate(self.status_msg, max_x - len(bar) - 3)
            _safe_addstr(stdscr, 1, 0, bar, curses.color_pair(6))

        if not visible:
            _safe_addstr(stdscr, list_top, 1, _truncate("No Store apps. Press 's' to sync or 'm' to switch mirror.", max_x - 2), curses.A_DIM)
        else:
            for row_i in range(list_height):
                idx = self.scroll_offset + row_i
                if idx >= len(visible):
                    break
                pkg = visible[idx]
                action = self.selections.get(pkg.name)
                line = format_package_row(pkg, action, max_x)
                y = list_top + row_i
                if idx == self.cursor:
                    attr = curses.A_REVERSE | curses.A_BOLD
                elif action == BatchAction.INSTALL:
                    attr = curses.color_pair(2) | curses.A_BOLD
                elif action == BatchAction.UPGRADE:
                    attr = curses.color_pair(3) | curses.A_BOLD
                elif action == BatchAction.REMOVE:
                    attr = curses.color_pair(4) | curses.A_BOLD
                elif pkg.state == PackageState.UPGRADABLE:
                    attr = curses.color_pair(3)
                else:
                    attr = curses.A_NORMAL
                _safe_addstr(stdscr, y, 0, line.ljust(max_x), attr)

        if footer_rows == 3:
            detail_y = max_y - 3
            if visible:
                cur_pkg = visible[self.cursor]
                sz = format_bytes(cur_pkg.estimated_install_bytes)
                info = f"{cur_pkg.name} {cur_pkg.display_version} ({sz}) [{cur_pkg.effective_category}]"
                _safe_addstr(stdscr, detail_y, 0, _truncate(info, max_x), curses.color_pair(6) | curses.A_BOLD)
                _safe_addstr(stdscr, detail_y + 1, 0, _truncate(cur_pkg.summary or "No description", max_x), curses.A_NORMAL)
            else:
                _safe_addstr(stdscr, detail_y, 0, _truncate(self.status_msg, max_x), curses.A_DIM)
        elif visible:
            cur_pkg = visible[self.cursor]
            _safe_addstr(stdscr, max_y - 2, 0, _truncate(f"{cur_pkg.name}: {cur_pkg.summary}", max_x), curses.color_pair(6))

        if max_x < 48:
            keys = "SPC:Mk l:Fnd f:Flt g:Cat m:Mir x:Run h:Hlp q:Q"
        else:
            keys = "SPC:Mark  l:Find  f:Flt  g:Cat  m:Mirror  u:Upg  s:Sync  x:Run  h:Help  q:Quit"
        _safe_addstr(stdscr, max_y - 1, 0, _truncate(keys, max_x - 1), curses.color_pair(1))
        stdscr.refresh()

    def _show_popup(self, stdscr: "curses._CursesWindow", title: str, lines: List[str]) -> None:
        max_y, max_x = stdscr.getmaxyx()
        scroll = 0
        while True:
            stdscr.erase()
            _safe_addstr(stdscr, 0, 0, f" {title} ".ljust(max_x), curses.color_pair(1) | curses.A_BOLD)
            body_h = max(1, max_y - 2)
            for i in range(body_h):
                idx = scroll + i
                if idx < len(lines):
                    _safe_addstr(stdscr, 1 + i, 0, _truncate(lines[idx], max_x))
            _safe_addstr(stdscr, max_y - 1, 0, "j/k:Scroll  Enter/Esc/q:Back", curses.color_pair(1))
            stdscr.refresh()
            ch = stdscr.getch()
            if ch in (curses.KEY_UP, ord("k"), ord("p")):
                scroll = max(0, scroll - 1)
            elif ch in (curses.KEY_DOWN, ord("j"), ord("n")):
                scroll = min(max(0, len(lines) - body_h), scroll + 1)
            elif ch in (27, ord("4"), ord("q"), ord("Q"), 10, 13, curses.KEY_ENTER, ord(" ")):
                break

    def _prompt_share_codes(self, stdscr: "curses._CursesWindow") -> None:
        buf = ""
        while True:
            stdscr.erase()
            max_y, max_x = stdscr.getmaxyx()
            _safe_addstr(stdscr, 0, 0, " Batch Share Codes (Key 5) ".ljust(max_x), curses.color_pair(1) | curses.A_BOLD)
            _safe_addstr(stdscr, 2, 0, "Enter space/comma-separated Hub share codes:")
            _safe_addstr(stdscr, 4, 0, f"> {buf}_", curses.color_pair(3) | curses.A_BOLD)
            _safe_addstr(stdscr, max_y - 1, 0, "Enter:Queue  Bksp:Del  Esc/4:Back", curses.color_pair(1))
            stdscr.refresh()
            ch = stdscr.getch()
            if ch in (27, ord("4")) and not buf:
                return
            if ch == 27:
                return
            if ch in (10, 13, curses.KEY_ENTER):
                tokens = [t for part in buf.split(",") for t in part.split() if t.strip()]
                matched, unknown = resolve_share_codes(tokens, self.packages)
                queued = 0
                for p in matched:
                    if p.state == PackageState.UPGRADABLE:
                        self.selections[p.name] = BatchAction.UPGRADE
                        queued += 1
                    elif p.state == PackageState.AVAILABLE:
                        self.selections[p.name] = BatchAction.INSTALL
                        queued += 1
                self.status_msg = f"Codes: {queued} queued" + (f", {len(unknown)} unknown" if unknown else "")
                return
            if ch in (curses.KEY_BACKSPACE, 127, 8):
                buf = buf[:-1]
            elif 32 <= ch <= 126:
                buf += chr(ch)

    def _show_help(self, stdscr: "curses._CursesWindow") -> None:
        lines = [
            f"cz-batch-store v{__version__} - 46-Key Ergonomic Controls",
            "",
            "j/k or n/p or Up/Dn : Move cursor",
            "Space               : Toggle mark ([+] Inst / [^] Upg / [-] Rem)",
            "Enter               : Package details",
            "l or /              : Live search (Esc clears)",
            "f or Tab            : Cycle filter (ALL/AVAIL/UPG/INST/QUEUE)",
            "g                   : Cycle category filter",
            "m                   : Switch mirror (APT-OSS / REG-GLB / REG-CN)",
            "u / a / c           : Mark all Upg / All Avail / Clear marks",
            "e / i               : Export / Import installed Store app list",
            "s                   : Sync active mirror",
            "x                   : Review (apt-get simulate) & run batch",
            "q                   : Quit (Esc only closes popups)",
        ]
        self._show_popup(stdscr, "Help", lines)

    def _show_details(self, stdscr: "curses._CursesWindow", pkg: StorePackage) -> None:
        lines = [
            f"Package : {pkg.name}",
            f"Version : {pkg.display_version}",
            f"State   : {pkg.state.value.upper()}",
            f"Category: {pkg.effective_category} ({pkg.architecture})",
            f"Size    : {format_bytes(pkg.estimated_install_bytes)} installed",
        ]
        if pkg.repo:
            lines.append(f"Repo    : {pkg.repo} (not the official Store)")
        if pkg.maintainer:
            lines.append(f"Author  : {pkg.maintainer}")
        if pkg.md5:
            lines.append(f"MD5     : {pkg.md5}")
        if pkg.depends:
            lines.append(f"Depends : {pkg.depends}")
        lines.append("")
        for dline in (pkg.description or pkg.summary or "No description.").splitlines():
            lines.append(dline)
        self._show_popup(stdscr, f"App: {pkg.name}", lines)

    def _ensure_sudo_for_ui(self, stdscr: "curses._CursesWindow") -> bool:
        if self.demo_mode or self.dry_run or is_root() or has_passwordless_sudo():
            return True
        curses.endwin()
        print("\n[cz-batch-store] Administrator privileges required for APT operation.")
        try:
            res = subprocess.run(["sudo", "-v"], check=False)
            ok = res.returncode == 0
        except OSError:
            ok = False
        stdscr.refresh()
        return ok

    def _run_sync(self, stdscr: "curses._CursesWindow") -> None:
        if self.demo_mode:
            self.status_msg = "Demo mode: sample catalog."
            return
        if self.source_mode == SourceMode.APT and not self._ensure_sudo_for_ui(stdscr):
            self.status_msg = "Sync canceled (sudo failed)."
            return

        logs: List[str] = []

        def _render_log(line: str) -> None:
            logs.append(line)
            max_y, max_x = stdscr.getmaxyx()
            stdscr.erase()
            _safe_addstr(stdscr, 0, 0, f" Syncing {self.source_mode.value}... ".ljust(max_x), curses.color_pair(1) | curses.A_BOLD)
            body_h = max(1, max_y - 2)
            for i, txt in enumerate(logs[-body_h:]):
                _safe_addstr(stdscr, 1 + i, 0, _truncate(txt, max_x))
            _safe_addstr(stdscr, max_y - 1, 0, "Please wait...", curses.color_pair(1))
            stdscr.refresh()

        if self.source_mode == SourceMode.APT:
            ok, msg = sync_store_repo(log=_render_log)
            if ok:
                sync_share_codes()
        else:
            ok, msg = sync_registry(self.source_mode, log=_render_log)
        self.reload_catalog()
        self.status_msg = msg if ok else f"Sync err: {msg}"

    def _confirm_and_execute(self, stdscr: "curses._CursesWindow") -> None:
        if not self.selections:
            self.status_msg = "Queue empty. Press Space to mark apps."
            return

        disk_check = estimate_batch_disk_check(
            self.selections,
            self.packages_by_name,
            use_apt_simulate=not self.demo_mode,
        )
        n_inst = sum(1 for a in self.selections.values() if a == BatchAction.INSTALL)
        n_upg = sum(1 for a in self.selections.values() if a == BatchAction.UPGRADE)
        n_rem = sum(1 for a in self.selections.values() if a == BatchAction.REMOVE)

        while True:
            stdscr.erase()
            max_y, max_x = stdscr.getmaxyx()
            hdr_attr = curses.color_pair(5) | curses.A_BOLD if disk_check.low_space_warning else curses.color_pair(1) | curses.A_BOLD
            _safe_addstr(stdscr, 0, 0, " Confirm Batch Transaction ".ljust(max_x), hdr_attr)

            row = 1
            _safe_addstr(stdscr, row, 0, f"Inst:{n_inst} Upg:{n_upg} Rem:{n_rem} Clean:{'Y' if self.auto_clean else 'N'}", curses.A_BOLD)
            row += 1
            sim_tag = "APT" if disk_check.apt_simulated else "EST"
            delta_str = ("+" if disk_check.net_delta_bytes > 0 else "") + format_bytes(disk_check.net_delta_bytes)
            _safe_addstr(
                stdscr,
                row,
                0,
                f"Disk({sim_tag}): {format_bytes(disk_check.free_bytes)} -> ~{format_bytes(disk_check.projected_free_bytes)} ({delta_str})",
            )
            row += 1

            if disk_check.low_space_warning:
                warn_mb = MIN_FREE_BYTES_AFTER_INSTALL // (1024 * 1024)
                _safe_addstr(stdscr, row, 0, f"WARNING: Projected free space < {warn_mb} MB!", curses.color_pair(4) | curses.A_BOLD)
                row += 1

            if disk_check.apt_error:
                _safe_addstr(stdscr, row, 0, _truncate(f"APT: {disk_check.apt_error}", max_x), curses.color_pair(4))
                row += 1
            if disk_check.extra_removals:
                _safe_addstr(stdscr, row, 0, f"ALSO REMOVES {len(disk_check.extra_removals)} (listed first):", curses.color_pair(4) | curses.A_BOLD)
                row += 1

            avail_rows = max(0, max_y - row - 1)
            items = [(n, BatchAction.REMOVE) for n in disk_check.extra_removals] + sorted(self.selections.items())
            for i in range(min(avail_rows, len(items))):
                name, act = items[i]
                pkg = self.packages_by_name.get(name)
                source = f" <{pkg.repo}>" if pkg and pkg.repo else ""
                _safe_addstr(stdscr, row + i, 0, _truncate(f" {_action_marker(act)} {name}{source}", max_x))

            prompt = "y:Proceed (LOW DISK!)  n/Esc:Cancel" if disk_check.low_space_warning else "y/Enter:Proceed  n/Esc:Cancel"
            _safe_addstr(stdscr, max_y - 1, 0, _truncate(prompt, max_x - 1), curses.color_pair(1))
            stdscr.refresh()

            ch = stdscr.getch()
            if ch in (ord("n"), ord("N"), 27, ord("q")):
                self.status_msg = "Batch canceled."
                return
            if ch in (ord("y"), ord("Y")) or (not disk_check.low_space_warning and ch in (10, 13, curses.KEY_ENTER)):
                break

        if not self._ensure_sudo_for_ui(stdscr):
            self.status_msg = "Batch canceled (sudo failed)."
            return

        # Run batch in background thread so UI stays responsive for live progress & Esc cancel
        cancel_event = threading.Event()
        state_lock = threading.Lock()
        logs: List[str] = []
        current_prog = [ProgressUpdate(0.0, "Starting...")]
        result_box: List[TransactionSummary] = []

        def _on_log(line: str) -> None:
            with state_lock:
                logs.append(line)

        def _on_prog(upd: ProgressUpdate) -> None:
            with state_lock:
                current_prog[0] = upd

        def _worker() -> None:
            if self.demo_mode:
                def _demo_runner(cmd, log_cb, prog_cb, cancel_ev):
                    for pct, phase in ((25.0, "Downloading archives..."), (65.0, "Unpacking packages..."), (95.0, "Setting up...")):
                        if cancel_ev and cancel_ev.is_set():
                            return 1, ["Cancelled"], True
                        if prog_cb:
                            prog_cb(ProgressUpdate(pct, phase))
                        if log_cb:
                            log_cb(f"[DEMO] {phase}")
                        time.sleep(0.12)
                    return 0, ["[DEMO] OK"], False

                res = execute_batch(
                    self.selections,
                    packages_by_name=self.packages_by_name,
                    source_mode=self.source_mode,
                    dry_run=True,
                    auto_clean=self.auto_clean,
                    log=_on_log,
                    progress=_on_prog,
                    cancel_event=cancel_event,
                    cmd_runner=_demo_runner,
                )
            else:
                res = execute_batch(
                    self.selections,
                    packages_by_name=self.packages_by_name,
                    source_mode=self.source_mode,
                    dry_run=self.dry_run,
                    auto_clean=self.auto_clean,
                    log=_on_log,
                    progress=_on_prog,
                    cancel_event=cancel_event,
                    allowed_removals=set(disk_check.extra_removals),
                )
            result_box.append(res)

        def _safe_worker() -> None:
            try:
                _worker()
            except Exception as exc:  # noqa: BLE001 - always report something
                result_box.append(crashed_summary(self.selections, exc))

        previous_sigint = signal.signal(signal.SIGINT, lambda *_: cancel_event.set())
        t = threading.Thread(target=_safe_worker, daemon=True)
        t.start()
        stdscr.nodelay(True)
        try:
            while t.is_alive():
                with state_lock:
                    prog = current_prog[0]
                    tail = list(logs)
                max_y, max_x = stdscr.getmaxyx()
                stdscr.erase()
                _safe_addstr(stdscr, 0, 0, " Executing Batch Transaction... ".ljust(max_x), curses.color_pair(1) | curses.A_BOLD)
                _safe_addstr(stdscr, 1, 0, format_progress_bar(prog.percent, max_x - 1), curses.color_pair(2) | curses.A_BOLD)
                _safe_addstr(stdscr, 2, 0, _truncate(prog.phase, max_x), curses.color_pair(6))
                body_h = max(0, max_y - 4)
                for i, txt in enumerate(tail[-body_h:] if body_h else []):
                    _safe_addstr(stdscr, 3 + i, 0, _truncate(txt, max_x), curses.A_DIM)
                foot = "Stopping after the current step..." if cancel_event.is_set() else "Esc/Ctrl+C:Cancel (never interrupts dpkg)"
                _safe_addstr(stdscr, max_y - 1, 0, _truncate(foot, max_x - 1), curses.color_pair(3 if cancel_event.is_set() else 1))
                stdscr.refresh()

                ch = stdscr.getch()
                if ch in (27, 3):  # Esc or Ctrl+C
                    cancel_event.set()
                time.sleep(0.08)
        finally:
            stdscr.nodelay(False)
            t.join()
            signal.signal(signal.SIGINT, previous_sigint)

        if result_box:
            self._show_summary(stdscr, result_box[0])
        self.selections.clear()
        self.reload_catalog()

    def _show_summary(self, stdscr: "curses._CursesWindow", summary: TransactionSummary) -> None:
        lines = [
            f"Succeeded: {len(summary.succeeded)}  Failed: {len(summary.failed)}",
            f"Fallback: {'YES' if summary.used_fallback else 'NO'}  Cache cleaned: {'YES' if summary.cleaned_cache else 'NO'}",
        ]
        if summary.cancelled:
            lines.append("Status: CANCELLED (dpkg state recovered)")
        lines.append("")
        for o in summary.outcomes:
            tag = "OK  " if o.success else "FAIL"
            lines.append(f"[{tag}] {o.action.value[:3].upper()} {o.package}: {o.message}")
        self._show_popup(stdscr, "Batch Summary", lines)

    def run(self, stdscr: "curses._CursesWindow") -> int:
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        stdscr.keypad(True)
        self._init_colors()
        self.reload_catalog()
        if not self.demo_mode:
            rec = reconcile_pending_journal()
            if rec.had_pending and rec.summary_message:
                for pkg_n, act in rec.remaining_actions.items():
                    if pkg_n in self.packages_by_name:
                        self.selections[pkg_n] = act
                self.status_msg = rec.summary_message

        while True:
            visible = self.filtered_packages()
            self._draw_main(stdscr, visible)
            ch = stdscr.getch()

            if self.searching:
                if ch in (10, 13, curses.KEY_ENTER):
                    self.searching = False
                elif ch == 27:
                    self.search_query = ""
                    self.searching = False
                    self.cursor = 0
                elif ch in (curses.KEY_BACKSPACE, 127, 8):
                    self.search_query = self.search_query[:-1]
                    self.cursor = 0
                elif 32 <= ch <= 126:
                    self.search_query += chr(ch)
                    self.cursor = 0
                continue

            if ch in (ord("q"), ord("Q")):
                return 0
            elif ch == 27:
                # Short Esc clears search/filter rather than accidentally quitting on Cardputer Zero
                if self.search_query:
                    self.search_query = ""
                    self.cursor = 0
                else:
                    self.status_msg = "Press 'q' to quit."
            elif ch in (curses.KEY_UP, ord("k"), ord("p")):
                if visible:
                    self.cursor = max(0, self.cursor - 1)
            elif ch in (curses.KEY_DOWN, ord("j"), ord("n")):
                if visible:
                    self.cursor = min(len(visible) - 1, self.cursor + 1)
            elif ch == curses.KEY_PPAGE:
                self.cursor = max(0, self.cursor - 5)
            elif ch == curses.KEY_NPAGE:
                if visible:
                    self.cursor = min(len(visible) - 1, self.cursor + 5)
            elif ch == ord(" "):
                if visible:
                    self.toggle_selection(visible[self.cursor])
            elif ch in (10, 13, curses.KEY_ENTER):
                if visible:
                    self._show_details(stdscr, visible[self.cursor])
            elif ch in (ord("/"), ord("l")):
                self.searching = True
            elif ch in (ord("f"), ord("F"), 9):
                self.filter_idx = (self.filter_idx + 1) % len(FILTERS)
                self.cursor = 0
                self.scroll_offset = 0
            elif ch in (ord("g"), ord("G")):
                self.category_idx = (self.category_idx + 1) % len(self.categories)
                self.cursor = 0
                self.scroll_offset = 0
            elif ch in (ord("m"), ord("M")):
                idx = (SOURCES.index(self.source_mode) + 1) % len(SOURCES)
                self.source_mode = SOURCES[idx]
                self.reload_catalog()
                if not self.demo_mode and self.source_mode != SourceMode.APT and not self.packages:
                    self._run_sync(stdscr)
            elif ch in (ord("u"), ord("U")):
                n = self.mark_all_upgrades()
                self.status_msg = f"Marked {n} upgradable."
            elif ch in (ord("a"), ord("A")):
                n = self.mark_all_visible_available()
                self.status_msg = f"Marked {n} available."
            elif ch in (ord("c"), ord("C")):
                self.selections.clear()
                self.status_msg = "Cleared marks."
            elif ch in (ord("e"), ord("E")):
                n, path = export_installed_store_apps(self.packages, DEFAULT_EXPORT_PATH)
                self.status_msg = f"Exported {n} apps -> {path.name}"
            elif ch in (ord("i"), ord("I")):
                saved = next((f for f in (DEFAULT_EXPORT_PATH, LEGACY_EXPORT_PATH) if f.is_file()), None)
                if saved is None:
                    self.status_msg = f"No profile at {DEFAULT_EXPORT_PATH}"
                else:
                    try:
                        sels, up_to_date, missing = plan_import_selections(saved, self.packages_by_name)
                    except (OSError, ValueError) as exc:
                        self.status_msg = f"Bad file: {exc}"
                    else:
                        self.selections.update(sels)
                        self.status_msg = f"Imported {len(sels)} queued ({len(up_to_date)} ok, {len(missing)} miss)"
            elif ch in (ord("s"), ord("S")):
                self._run_sync(stdscr)
            elif ch in (ord("x"), ord("X")):
                self._confirm_and_execute(stdscr)
            elif ch == ord("4"):
                if self.search_query:
                    self.search_query = ""
                    self.cursor = 0
            elif ch == ord("5"):
                self._prompt_share_codes(stdscr)
            elif ch == ord("6") and visible:
                p = visible[self.cursor]
                if p.state == PackageState.AVAILABLE:
                    self.selections[p.name] = BatchAction.INSTALL
                    self.status_msg = f"Marked {p.name} for install"
            elif ch == ord("7") and visible:
                p = visible[self.cursor]
                if p.state == PackageState.UPGRADABLE:
                    self.selections[p.name] = BatchAction.UPGRADE
                    self.status_msg = f"Marked {p.name} for upgrade"
            elif ch == ord("8") and visible:
                p = visible[self.cursor]
                if p.state in (PackageState.INSTALLED, PackageState.UPGRADABLE):
                    self.selections[p.name] = BatchAction.REMOVE
                    self.status_msg = f"Marked {p.name} for remove"
            elif ch in (ord("?"), ord("h"), ord("H")):
                self._show_help(stdscr)


def launch_tui(
    *,
    demo_mode: bool = False,
    dry_run: bool = False,
    source_mode: SourceMode = SourceMode.APT,
    auto_clean: bool = True,
) -> int:
    app = BatchStoreTUI(
        demo_mode=demo_mode,
        dry_run=dry_run,
        source_mode=source_mode,
        auto_clean=auto_clean,
    )
    return curses.wrapper(app.run)
