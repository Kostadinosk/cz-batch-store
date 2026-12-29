"""Unit and integration tests for cz-batch-store v2.1.0."""

from __future__ import annotations

import fcntl
import gzip
import hashlib
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from cz_batch_store.cli import main as cli_main
from cz_batch_store.disk import estimate_batch_disk_check, format_bytes, parse_apt_simulate_output
from cz_batch_store.dpkg_state import annotate_package_states, compare_versions
from cz_batch_store.fbui import FramebufferStoreApp, apply_shift
from cz_batch_store.models import BatchAction, PackageState, StorePackage
from cz_batch_store.profiles import export_installed_store_apps, plan_import_selections
from cz_batch_store.registry import parse_registry_json, verify_file_md5
from cz_batch_store.repo import (
    ensure_repo_registered,
    find_store_index_files,
    is_repo_registered,
    load_store_packages,
    parse_packages_text,
)
from cz_batch_store.runner import execute_batch, is_apt_lock_held, parse_apt_status_line, wait_for_apt_lock
from cz_batch_store.tui import format_package_row, format_progress_bar


SAMPLE_PACKAGES = """Package: cz-alpha
Version: 1.0.0
Architecture: arm64
Section: utils
Installed-Size: 1024
Size: 300000
Description: Alpha test utility
 Detailed multi-line description for Alpha.

Package: cz-alpha
Version: 1.2.0~rc1
Architecture: arm64
Section: utils
Installed-Size: 1200
Size: 350000
Description: Alpha test utility (RC)

Package: cz-beta
Version: 2.0.0
Architecture: arm64
Section: net
Installed-Size: 2048
Size: 500000
Description: Beta network tool
"""


class TestVersionComparison(unittest.TestCase):
    def test_debian_versions(self) -> None:
        self.assertEqual(compare_versions("1.0.0", "1.0.0"), 0)
        self.assertEqual(compare_versions("1.0.0", "1.2.0"), -1)
        self.assertEqual(compare_versions("1.2.0~rc1", "1.2.0"), -1)
        self.assertEqual(compare_versions("1:0.1", "9.9.9"), 1)
        self.assertEqual(compare_versions("1.10.0", "1.2.0"), 1)


class TestRepoIsolationAndParsing(unittest.TestCase):
    def test_repo_registration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "cardputerzero.list"
            self.assertFalse(is_repo_registered(src))
            ok, _ = ensure_repo_registered(src)
            self.assertTrue(ok)
            self.assertTrue(is_repo_registered(src))

    def test_strict_store_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lists_dir = Path(tmp)
            (lists_dir / "deb.debian.org_debian_dists_trixie_main_binary-arm64_Packages").write_text(
                "Package: bash\nVersion: 5.2\nDescription: GNU Bourne Again SHell\n",
                encoding="utf-8",
            )
            store_idx = lists_dir / "cardputer-zero-repo.oss-cn-shenzhen.aliyuncs.com_packages_dists_stable_main_binary-arm64_Packages.gz"
            with gzip.open(store_idx, "wt", encoding="utf-8") as fh:
                fh.write(SAMPLE_PACKAGES)

            found = find_store_index_files(lists_dir)
            self.assertEqual(len(found), 1)
            pkgs = load_store_packages(lists_dir)
            self.assertEqual([p.name for p in pkgs], ["cz-alpha", "cz-beta"])
            self.assertEqual(pkgs[0].version, "1.2.0~rc1")


class TestDiskSpaceAndAptSimulate(unittest.TestCase):
    def test_parse_apt_simulate_additional_and_freed(self) -> None:
        sim_install = (
            "Need to get 12.5 MB of archives.\n"
            "After this operation, 48.2 MB of additional disk space will be used.\n"
        )
        parsed = parse_apt_simulate_output(sim_install)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertAlmostEqual(parsed[0], 48_200_000, delta=1000)
        self.assertAlmostEqual(parsed[1], 12_500_000, delta=1000)

        sim_remove = "After this operation, 15.0 MB disk space will be freed.\n"
        parsed_rem = parse_apt_simulate_output(sim_remove)
        self.assertIsNotNone(parsed_rem)
        assert parsed_rem is not None
        self.assertEqual(parsed_rem[0], -15_000_000)

    def test_low_disk_warning_with_simulated_deps(self) -> None:
        pkg = StorePackage(name="cz-big", version="1.0", installed_size_kb=100)
        with (
            mock.patch("cz_batch_store.disk.get_disk_usage", return_value=(16 * 1024**3, 600 * 1024**2)),
            mock.patch("cz_batch_store.disk.probe_apt_disk_delta", return_value=(120 * 1024**2, 30 * 1024**2)),
        ):
            res = estimate_batch_disk_check({"cz-big": BatchAction.INSTALL}, {"cz-big": pkg}, use_apt_simulate=True)
            self.assertTrue(res.apt_simulated)
            self.assertTrue(res.low_space_warning)
            self.assertEqual(res.projected_free_bytes, 450 * 1024**2)

    def test_format_bytes(self) -> None:
        self.assertEqual(format_bytes(512 * 1024**2), "512M")
        self.assertEqual(format_bytes(1536 * 1024**2), "1.5G")


class TestRegistryAndProfiles(unittest.TestCase):
    def test_parse_registry_json_and_md5(self) -> None:
        payload = {
            "apps": [
                {
                    "package": "cz-radio",
                    "version": "1.3.0",
                    "category": "Radio",
                    "description": "SDR scanner\nFull details",
                    "download": {
                        "url": "https://example.com/cz-radio_1.3.0_arm64.deb",
                        "md5": "098f6bcd4621d373cade4e832627b4f6",
                        "size": 204800,
                    },
                }
            ]
        }
        pkgs = parse_registry_json(json.dumps(payload))
        self.assertEqual(len(pkgs), 1)
        self.assertEqual(pkgs[0].effective_category, "radio")

        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "test.deb"
            f.write_bytes(b"test")
            expected = hashlib.md5(b"test").hexdigest()
            self.assertTrue(verify_file_md5(f, expected))
            self.assertFalse(verify_file_md5(f, "0" * 32))

    def test_export_and_import_profile(self) -> None:
        pkgs = annotate_package_states(
            parse_packages_text(SAMPLE_PACKAGES),
            installed_map={"cz-alpha": ("1.0.0", 1024)},
        )
        by_name = {p.name: p for p in pkgs}
        with tempfile.TemporaryDirectory() as tmp:
            prof = Path(tmp) / "apps.txt"
            count, _ = export_installed_store_apps(pkgs, prof)
            self.assertEqual(count, 1)
            prof.write_text(prof.read_text() + "cz-beta\ncz-nonexistent\n", encoding="utf-8")
            sels, up_to_date, missing = plan_import_selections(prof, by_name)
            self.assertEqual(sels, {"cz-alpha": BatchAction.UPGRADE, "cz-beta": BatchAction.INSTALL})
            self.assertEqual(up_to_date, [])
            self.assertEqual(missing, ["cz-nonexistent"])


class TestBatchRunnerLockProgressCancelAndClean(unittest.TestCase):
    def test_apt_lock_detection_and_wait(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_file = Path(tmp) / "lock-frontend"
            lock_file.write_text("", encoding="utf-8")
            # Unlocked fast path
            self.assertIsNone(is_apt_lock_held([lock_file]))
            ok, _ = wait_for_apt_lock(lock_paths=[lock_file], timeout=1.0)
            self.assertTrue(ok)

            # Hold lock and verify timeout + cancel
            fd = os.open(str(lock_file), os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertEqual(is_apt_lock_held([lock_file]), lock_file)
                cancel = threading.Event()
                cancel.set()
                ok2, msg2 = wait_for_apt_lock(lock_paths=[lock_file], timeout=5.0, cancel_event=cancel)
                self.assertFalse(ok2)
                self.assertIn("Cancelled", msg2)
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)

    def test_parse_apt_status_line(self) -> None:
        upd = parse_apt_status_line("pmstatus:cz-wifi:42.50:Unpacking cz-wifi (arm64)")
        self.assertIsNotNone(upd)
        assert upd is not None
        self.assertAlmostEqual(upd.percent, 42.5)
        self.assertEqual(upd.package, "cz-wifi")

    def test_batch_success_triggers_auto_clean(self) -> None:
        calls = []

        def fake_runner(cmd, log_cb, prog_cb, cancel_ev):
            calls.append(list(cmd))
            return 0, ["OK"], False

        summary = execute_batch(
            {"cz-a": BatchAction.INSTALL, "cz-b": BatchAction.INSTALL},
            dry_run=False,
            auto_clean=True,
            cmd_runner=fake_runner,
        )
        self.assertTrue(summary.all_ok)
        self.assertTrue(summary.cleaned_cache)
        self.assertTrue(any("clean" in c for c in calls))

    def test_fault_tolerant_fallback_isolates_broken_package(self) -> None:
        def fake_runner(cmd, log_cb, prog_cb, cancel_ev):
            if "cz-broken" in cmd:
                return 100, ["E: Unable to correct problems, you have held broken packages."], False
            return 0, ["Unpacking... Setting up..."], False

        summary = execute_batch(
            {"cz-good1": BatchAction.INSTALL, "cz-broken": BatchAction.INSTALL, "cz-good2": BatchAction.INSTALL},
            dry_run=True,
            cmd_runner=fake_runner,
        )
        self.assertTrue(summary.used_fallback)
        self.assertEqual([o.package for o in summary.succeeded], ["cz-good1", "cz-good2"])
        self.assertEqual([o.package for o in summary.failed], ["cz-broken"])

    def test_cancel_event_triggers_dpkg_recovery(self) -> None:
        calls = []
        cancel = threading.Event()

        def fake_runner(cmd, log_cb, prog_cb, cancel_ev):
            calls.append(list(cmd))
            if "apt-get" in cmd:
                cancel.set()
                return 1, ["Terminated"], True
            return 0, ["dpkg configured"], False

        summary = execute_batch(
            {"cz-a": BatchAction.INSTALL},
            dry_run=False,
            cancel_event=cancel,
            cmd_runner=fake_runner,
        )
        self.assertTrue(summary.cancelled)
        self.assertTrue(any("--configure" in c for c in calls))


class TestTUIFramebufferAndCLI(unittest.TestCase):
    def test_compact_row_and_progress_bar_widths(self) -> None:
        pkg = StorePackage(
            name="cz-very-long-package-name-for-test",
            version="1.2.3-rc1",
            installed_size_kb=512,
            summary="A very long summary that must clip cleanly on 320x170 screens",
            state=PackageState.UPGRADABLE,
            installed_version="1.0.0",
        )
        for width in (32, 40, 53, 80, 120):
            self.assertLessEqual(len(format_package_row(pkg, BatchAction.UPGRADE, width)), width)
            self.assertLessEqual(len(format_progress_bar(67.5, width)), width)

    def test_fbui_v21_search_detail_auth_shift_and_scrolling(self) -> None:
        self.assertEqual(apply_shift("a", True), "A")
        self.assertEqual(apply_shift("/", True), "?")

        app = FramebufferStoreApp(demo_mode=True)
        # Live search
        app.handle_key("/")
        self.assertTrue(app.searching)
        for ch in "wifi":
            app.handle_key(ch)
        self.assertEqual([p.name for p in app.filtered_packages()], ["cz-wifi-scanner"])
        app.handle_key("ENTER")
        self.assertFalse(app.searching)
        # Detail screen
        app.handle_key("ENTER")
        self.assertEqual(app.mode, "DETAIL")
        canvas = app.render()
        self.assertEqual(len(canvas.to_rgb565(bgr=True)), 320 * 170 * 2)
        app.handle_key("ESC")
        self.assertEqual(app.mode, "LIST")
        # Clear search with Esc
        app.handle_key("ESC")
        self.assertEqual(app.search_query, "")
        # Auth modal rendering
        app.mode = "AUTH"
        app.auth_password = "secret"
        self.assertEqual(len(app.render().to_bgra32()), 320 * 170 * 4)

    def test_cli_fb_graceful_fallback_to_tui(self) -> None:
        with (
            mock.patch("cz_batch_store.cli.launch_fbui", side_effect=RuntimeError("no fb")),
            mock.patch("cz_batch_store.cli.launch_tui", return_value=0) as mock_tui,
            mock.patch("sys.stdin.isatty", return_value=True),
            mock.patch("sys.stdout.isatty", return_value=True),
        ):
            rc = cli_main(["--ui", "fb", "--demo"])
            self.assertEqual(rc, 0)
            mock_tui.assert_called_once()




class TestOfficialStoreAlignmentV22(unittest.TestCase):
    def test_pending_journal_reconciliation_settled_and_partial(self) -> None:
        from cz_batch_store.journal import reconcile_pending_journal, write_pending_journal

        pkgs = {
            "cz-a": StorePackage(name="cz-a", version="1.0.0"),
            "cz-b": StorePackage(name="cz-b", version="2.0.0"),
        }
        with tempfile.TemporaryDirectory() as tmp:
            jpath = Path(tmp) / "pending.json"
            write_pending_journal(
                {"cz-a": BatchAction.INSTALL, "cz-b": BatchAction.UPGRADE},
                pkgs,
                installed_map={"cz-b": ("1.5.0", 200)},
                journal_path=jpath,
            )
            self.assertTrue(jpath.is_file())
            # Partial power loss: cz-a installed, cz-b still at 1.5.0
            rep = reconcile_pending_journal(
                installed_map={"cz-a": ("1.0.0", 100), "cz-b": ("1.5.0", 200)},
                journal_path=jpath,
            )
            self.assertTrue(rep.had_pending)
            self.assertTrue(rep.cleared)
            self.assertFalse(jpath.exists())
            self.assertEqual(rep.completed_pkgs, ["cz-a"])
            self.assertEqual(rep.remaining_actions, {"cz-b": BatchAction.UPGRADE})

    def test_review_status_approved_guard_and_share_codes(self) -> None:
        from cz_batch_store.registry import resolve_share_codes

        payload = {
            "apps": [
                {"package": "cz-ok", "version": "1.0.0", "review_status": "approved", "share_code": "OK123"},
                {"package": "cz-beta-unrev", "version": "0.1.0", "review_status": "pending", "share_code": "PEND1"},
            ]
        }
        approved_only = parse_registry_json(json.dumps(payload), allow_unapproved=False)
        self.assertEqual([p.name for p in approved_only], ["cz-ok"])

        all_pkgs = parse_registry_json(json.dumps(payload), allow_unapproved=True)
        self.assertEqual(len(all_pkgs), 2)

        matched, unknown = resolve_share_codes(["ok123", "NOPE99"], approved_only)
        self.assertEqual([p.name for p in matched], ["cz-ok"])
        self.assertEqual(unknown, ["NOPE99"])

    def test_fbui_number_keys_and_share_code_modal(self) -> None:
        app = FramebufferStoreApp(demo_mode=True)
        # Key 5 opens SHARE modal and queues WIFI01 + GPIO03
        app.handle_key("5")
        self.assertEqual(app.mode, "SHARE")
        for ch in "wifi01 gpio03":
            app.handle_key("SPACE" if ch == " " else ch)
        app.handle_key("ENTER")
        self.assertEqual(app.mode, "LIST")
        self.assertEqual(app.selections.get("cz-wifi-scanner"), BatchAction.INSTALL)
        self.assertEqual(app.selections.get("cz-gpio-monitor"), BatchAction.UPGRADE)

        # Key 6/7/8 shortcuts on cursor
        app.selections.clear()
        app.cursor = 0  # cz-ble-hid (AVAILABLE)
        app.handle_key("6")
        self.assertEqual(app.selections.get("cz-ble-hid"), BatchAction.INSTALL)

        # CLI --share-codes in demo mode
        self.assertEqual(cli_main(["--demo", "--share-codes", "WIFI01", "GPIO03"]), 0)

    def test_app_builder_manifest_valid(self) -> None:
        manifest = Path("app-builder.json")
        self.assertTrue(manifest.is_file())
        data = json.loads(manifest.read_text(encoding="utf-8"))
        self.assertEqual(data["package_name"], "cz-batch-store")
        self.assertEqual(data["version"], "2.2.0")
        self.assertIn("store", data)


if __name__ == "__main__":
    unittest.main()
