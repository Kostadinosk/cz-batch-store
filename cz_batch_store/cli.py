# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Konstantinos Kourtis
"""Command-line interface and smart UI router (TUI / Framebuffer) for cz-batch-store."""

from __future__ import annotations

import argparse
import signal
import sys
import threading
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from . import __version__
from .config import DEFAULT_EXPORT_PATH, MIN_FREE_BYTES_AFTER_INSTALL, ensure_sudo
from .disk import estimate_batch_disk_check, format_bytes, get_disk_usage
from .dpkg_state import annotate_package_states
from .fbui import find_framebuffer_device, find_keyboard_device, launch_fbui
from .models import BatchAction, PackageState, SourceMode, StorePackage
from .profiles import export_installed_store_apps, plan_import_selections, repos_in_file
from . import repos
from .journal import clear_pending_journal, reconcile_pending_journal
from .registry import annotate_share_codes, load_cached_registry, resolve_share_codes, sync_registry, sync_share_codes
from .repo import load_demo_packages, load_store_packages, sync_source, sync_store_repo
from .runner import execute_batch
from .tui import launch_tui


def _load_catalog(demo: bool, source_mode: SourceMode, allow_unapproved: bool = False) -> List[StorePackage]:
    if demo:
        pkgs = load_demo_packages()
        fake_installed = {
            "cz-gpio-monitor": ("2.0.0", 250),
            "cz-retro-term": ("1.2.0", 1540),
            "cz-note-pad": ("0.8.1", 310),
        }
        return annotate_package_states(pkgs, installed_map=fake_installed)
    if source_mode == SourceMode.APT:
        packages = load_store_packages()
        annotate_share_codes(packages)
        return annotate_package_states(packages)
    return annotate_package_states(load_cached_registry(source_mode, allow_unapproved=allow_unapproved))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cz-batch-store",
        description="Cardputer Zero Bulk Store Installer (TUI + Native 320x170 Framebuffer + CLI).",
    )
    parser.add_argument("--version", action="version", version=f"cz-batch-store {__version__}")
    parser.add_argument("--ui", choices=("auto", "tui", "fb"), default="auto", help="Interactive UI backend")
    parser.add_argument(
        "--source",
        choices=("apt", "registry-global", "registry-cn"),
        default="apt",
        help="Catalog source mirror (default: apt)",
    )
    parser.add_argument("--demo", action="store_true", help="Run with built-in offline demo catalog")
    parser.add_argument("--dry-run", action="store_true", help="Simulate APT transactions without modifying system")
    parser.add_argument("--no-clean", action="store_true", help="Skip automatic `apt-get clean` after installs")
    parser.add_argument("--sync", action="store_true", help="Register & sync active Cardputer Zero Store source")
    parser.add_argument("--list", action="store_true", help="List isolated Cardputer Zero Store apps and status")
    parser.add_argument("--install", nargs="+", metavar="PKG", help="Batch-install specified Store package(s)")
    parser.add_argument("--remove", nargs="+", metavar="PKG", help="Batch-remove specified Store package(s)")
    parser.add_argument("--upgrade-all", action="store_true", help="Batch-upgrade all upgradable Store packages")
    parser.add_argument("--share-codes", nargs="+", metavar="CODE", help="Resolve CardputerZero Hub share codes and batch-install/upgrade")
    parser.add_argument("--allow-unapproved", action="store_true", help="Include unapproved/staging registry entries")
    parser.add_argument(
        "--export",
        nargs="?",
        const=str(DEFAULT_EXPORT_PATH),
        metavar="PATH",
        help="Save installed apps and added repositories (setup.json; a .txt path saves names only)",
    )
    parser.add_argument(
        "--import",
        dest="import_path",
        metavar="PATH",
        help="Install/upgrade the apps in a setup or profile file",
    )
    parser.add_argument("--add-repos", action="store_true", help="With --import: also add the repositories the file names")
    parser.add_argument("--repos", action="store_true", help="List added repositories")
    parser.add_argument("--add-repo", nargs=2, metavar=("NAME", "URL"), help="Add an APT repository (needs --key or --unsigned)")
    parser.add_argument("--remove-repo", metavar="NAME", help="Remove an added repository")
    parser.add_argument("--key", metavar="FILE_OR_URL", help="With --add-repo: the repository's public signing key")
    parser.add_argument("--unsigned", action="store_true", help="With --add-repo: do not check signatures")
    parser.add_argument("--suite", default="stable", help="With --add-repo (default: stable)")
    parser.add_argument("--component", default="main", help="With --add-repo (default: main)")
    parser.add_argument("--force-low-disk", action="store_true", help="Proceed even if projected free space < 512 MB")
    parser.add_argument("--allow-removals", action="store_true", help="Also remove packages that depend on or conflict with your choices")
    parser.add_argument("--resume", action="store_true", help="Run the actions an interrupted batch did not finish")
    parser.add_argument("--discard-pending", action="store_true", help="Forget the actions of an interrupted batch")
    return parser


def _manage_repos(args: argparse.Namespace) -> int:
    try:
        if args.add_repo or args.remove_repo:
            if not ensure_sudo():
                print("ERROR: Administrator rights are needed to change repositories.", file=sys.stderr)
                return 1
        if args.remove_repo:
            repos.remove_repo(args.remove_repo)
            print(f"Removed repository {args.remove_repo}. Apps installed from it stay installed.")
        if args.add_repo:
            name, url = args.add_repo
            key = repos.read_key(args.key) if args.key else ""
            added = repos.Repo(name, url, args.suite, args.component, key, trusted=args.unsigned and not key)
            existed = added in repos.load_repos()
            repos.add_repo(added)
            ok, message = sync_source(repos.source_file(added), log=print)
            if not ok:
                if not existed:
                    repos.remove_repo(name)  # a source apt cannot read breaks every later update
                print(f"ERROR: {name} could not be synced, so it was not added: {message}", file=sys.stderr)
                return 1
            print(f"Added repository {name}.")
            if added.trusted:
                print("WARNING: unsigned. Anyone who controls that server or the connection to it can run code as root.")
            return 0
    except (OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    if args.repos:
        for r in repos.load_repos():
            print(f"  {r.name:20s} {'unsigned' if r.trusted else 'signed':8s} {r.url} {r.suite} {r.component}")
    return 0


def _add_file_repos(path: Path, allowed: bool) -> int:
    """Offer the repositories a setup file names. Adding one needs --add-repos."""
    wanted = [r for r in repos_in_file(path) if r not in repos.load_repos()]
    for r in wanted:
        print(f"The file names repository '{r.name}': {r.url} ({'UNSIGNED' if r.trusted else 'signed'})")
    if not wanted:
        return 0
    if not allowed:
        print("Not added. Re-run with --add-repos if you trust them.")
        return 0
    if not ensure_sudo():
        print("ERROR: Administrator rights are needed to add repositories.", file=sys.stderr)
        return 1
    for r in wanted:
        repos.add_repo(r)
    ok, message = sync_store_repo(log=print)
    print(message)
    return 0 if ok else 1


def _launch_interactive(args: argparse.Namespace, source_mode: SourceMode) -> int:
    auto_clean = not args.no_clean
    if args.ui == "fb":
        try:
            return launch_fbui(demo_mode=args.demo, dry_run=args.dry_run, source_mode=source_mode, auto_clean=auto_clean)
        except (RuntimeError, OSError) as exc:
            if sys.stdin.isatty() and sys.stdout.isatty():
                print(f"[cz-batch-store] Framebuffer unavailable ({exc}); falling back to TUI.", file=sys.stderr)
                return launch_tui(demo_mode=args.demo, dry_run=args.dry_run, source_mode=source_mode, auto_clean=auto_clean)
            raise
    if args.ui == "tui":
        return launch_tui(demo_mode=args.demo, dry_run=args.dry_run, source_mode=source_mode, auto_clean=auto_clean)

    # Auto mode: use native framebuffer when launched without TTY (e.g., APPLaunch / cardputerzero-launcher)
    if (not sys.stdin.isatty() or not sys.stdout.isatty()) and find_framebuffer_device() and find_keyboard_device():
        return launch_fbui(demo_mode=args.demo, dry_run=args.dry_run, source_mode=source_mode, auto_clean=auto_clean)
    return launch_tui(demo_mode=args.demo, dry_run=args.dry_run, source_mode=source_mode, auto_clean=auto_clean)


def _run_cancellable(selections: Dict[str, BatchAction], **kwargs):
    """execute_batch with Ctrl+C turned into a safe cancel."""
    cancel = threading.Event()
    previous = signal.signal(signal.SIGINT, lambda *_: cancel.set())
    try:
        return execute_batch(selections, cancel_event=cancel, **kwargs)
    finally:
        signal.signal(signal.SIGINT, previous)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    source_mode = SourceMode(args.source)

    if args.repos or args.add_repo or args.remove_repo:
        return _manage_repos(args)

    headless = any([
        args.sync,
        args.list,
        args.install,
        args.remove,
        args.upgrade_all,
        args.export is not None,
        args.import_path is not None,
        args.share_codes is not None,
        args.resume,
        args.discard_pending,
    ])

    if not headless:
        return _launch_interactive(args, source_mode)

    pending: Dict[str, BatchAction] = {}
    if args.discard_pending:
        clear_pending_journal()
        print("Forgot the interrupted batch.")
        if not any([args.sync, args.list, args.install, args.remove, args.upgrade_all, args.export, args.import_path, args.share_codes]):
            return 0
    if not args.demo:
        rec = reconcile_pending_journal()
        if rec.had_pending and rec.summary_message:
            print(f"[Recovery] {rec.summary_message}")
            pending = rec.remaining_actions
            if pending and not args.resume:
                listed = ", ".join(f"{a.value} {n}" for n, a in sorted(pending.items()))
                print(f"  Unfinished: {listed}. Use --resume to run them or --discard-pending to forget them.")

    if args.sync:
        if source_mode == SourceMode.APT:
            if not ensure_sudo():
                print("ERROR: Administrator rights are needed to sync.", file=sys.stderr)
                return 1
            ok, msg = sync_store_repo(log=print)
            if ok:
                sync_share_codes()
        else:
            ok, msg = sync_registry(source_mode, allow_unapproved=args.allow_unapproved, log=print)
        print(msg)
        if not ok and not any([args.list, args.install, args.remove, args.upgrade_all, args.export, args.import_path]):
            return 1

    if args.import_path is not None and not args.demo and Path(args.import_path).is_file():
        try:
            if _add_file_repos(Path(args.import_path), args.add_repos):
                return 1
        except (OSError, ValueError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1

    catalog = _load_catalog(demo=args.demo, source_mode=source_mode, allow_unapproved=args.allow_unapproved)
    if args.share_codes and not args.demo and catalog and not any(p.share_code for p in catalog):
        sync_share_codes(log=print)
        annotate_share_codes(catalog)
    by_name = {p.name: p for p in catalog}

    if args.export is not None:
        count, out_path = export_installed_store_apps(catalog, Path(args.export))
        print(f"Exported {count} installed Store app(s) to {out_path}")
        if not any([args.list, args.install, args.remove, args.upgrade_all, args.import_path]):
            return 0

    if args.list:
        _, free = get_disk_usage()
        print(f"Cardputer Zero Store [{source_mode.value}] ({len(catalog)} apps) | Rootfs free: {format_bytes(free)}")
        for pkg in catalog:
            sz = format_bytes(pkg.estimated_install_bytes)
            print(f"  {pkg.state.value.upper():10s} {pkg.name:24s} {pkg.display_version:16s} {sz:>6s}  [{pkg.effective_category}]{f' <{pkg.repo}>' if pkg.repo else ''} {pkg.summary}")
        if not any([args.install, args.remove, args.upgrade_all, args.import_path]):
            return 0

    selections: Dict[str, BatchAction] = dict(pending) if args.resume else {}

    if args.import_path is not None:
        imp = Path(args.import_path)
        if not imp.is_file():
            print(f"ERROR: Profile file not found: {imp}", file=sys.stderr)
            return 1
        try:
            imp_sels, up_to_date, missing = plan_import_selections(imp, by_name)
        except (OSError, ValueError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        selections.update(imp_sels)
        print(f"Profile '{imp}': {len(imp_sels)} queued, {len(up_to_date)} already up-to-date, {len(missing)} not in Store.")
        if missing:
            print(f"  Skipped unknown packages: {', '.join(missing)}", file=sys.stderr)

    if args.upgrade_all:
        for pkg in catalog:
            if pkg.state == PackageState.UPGRADABLE:
                selections[pkg.name] = BatchAction.UPGRADE

    if args.share_codes:
        matched, unknown = resolve_share_codes(args.share_codes, catalog)
        if unknown:
            print(f"Warning: unknown share code(s): {', '.join(unknown)}", file=sys.stderr)
        for pkg in matched:
            if pkg.state == PackageState.UPGRADABLE:
                selections[pkg.name] = BatchAction.UPGRADE
            elif pkg.state == PackageState.AVAILABLE:
                selections[pkg.name] = BatchAction.INSTALL
            else:
                print(f"Note: {pkg.name} ({pkg.share_code}) is already up-to-date.")

    for name in args.install or []:
        if name not in by_name:
            print(f"Warning: '{name}' not found in Store index (skipping).", file=sys.stderr)
            continue
        selections[name] = BatchAction.INSTALL

    for name in args.remove or []:
        if name not in by_name:
            print(f"Warning: '{name}' not found in Store index (skipping).", file=sys.stderr)
            continue
        selections[name] = BatchAction.REMOVE

    if not selections:
        print("No valid Store actions queued.")
        return 0

    disk_check = estimate_batch_disk_check(
        selections,
        by_name,
        use_apt_simulate=(not args.demo),
    )
    if disk_check.apt_error:
        print(f"Warning: couldn't plan with apt ({disk_check.apt_error}); sizes are estimates.", file=sys.stderr)
    extra = disk_check.extra_removals
    if extra:
        print(f"This batch would also remove: {', '.join(extra)}", file=sys.stderr)
        if not args.allow_removals:
            print("ERROR: Nothing was changed. Re-run with --allow-removals to allow it.", file=sys.stderr)
            return 2
    if disk_check.low_space_warning and not args.force_low_disk:
        warn_mb = MIN_FREE_BYTES_AFTER_INSTALL // (1024 * 1024)
        print(
            f"ERROR: Projected free space ({format_bytes(disk_check.projected_free_bytes)}) "
            f"is below the {warn_mb} MB safety floor. Re-run with --force-low-disk to override.",
            file=sys.stderr,
        )
        return 2

    if args.demo:
        def _demo_runner(cmd, log_cb, prog_cb, cancel_ev):
            if log_cb:
                log_cb(f"[DEMO] {' '.join(cmd)}")
            return 0, ["[DEMO] OK"], False

        summary = _run_cancellable(
            selections,
            packages_by_name=by_name,
            source_mode=source_mode,
            dry_run=True,
            auto_clean=(not args.no_clean),
            log=print,
            cmd_runner=_demo_runner,
        )
    else:
        if not args.dry_run and not ensure_sudo():
            print("ERROR: Administrator rights are needed. Run from a terminal or with passwordless sudo.", file=sys.stderr)
            return 1
        summary = _run_cancellable(
            selections,
            packages_by_name=by_name,
            source_mode=source_mode,
            dry_run=args.dry_run,
            auto_clean=(not args.no_clean),
            log=print,
            allowed_removals=set(extra),
        )

    print(
        f"\nBatch finished: {len(summary.succeeded)} succeeded, {len(summary.failed)} failed"
        + (" (fault-tolerant fallback used)" if summary.used_fallback else "")
        + (" [cache cleaned]" if summary.cleaned_cache else "")
    )
    for o in summary.outcomes:
        tag = "OK" if o.success else "FAIL"
        print(f"  [{tag}] {o.action.value} {o.package}: {o.message}")

    return 0 if summary.all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
