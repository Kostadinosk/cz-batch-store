"""Regression tests for the 2.2.0 audit findings. IDs in names refer to the audit."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from cz_batch_store import __version__, cli, config, journal, registry, repo, runner
from cz_batch_store.disk import estimate_batch_disk_check
from cz_batch_store.fbui import FramebufferStoreApp
from cz_batch_store.models import BatchAction, PackageState, SourceMode, StorePackage

ROOT = Path(__file__).resolve().parent.parent
MIB = 1024 * 1024


def entry(name="cz-a", status="approved", **download):
    """An entry shaped like the live registry (schema 2)."""
    dl = {"type": "apt", "package": name, "url": f"https://example.com/{name}.deb", "sha256": "a" * 64, "md5": "b" * 32, "size": 3 * MIB}
    dl.update(download)
    item = {"uuid": "u-" + name, "share_code": "DOOM", "title": "Title", "summary": "Sum", "version": "1.0", "categories": ["Games"],
            "author": {"display_name": "Someone"}, "download": dl}
    if status is not None:
        item["review"] = {"status": status}
    return item


def reg(*entries):
    return json.dumps({"schema_version": 2, "apps": list(entries)})


class Sandbox(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.journal = self.tmp / "state" / "pending.json"
        for patcher in (
            mock.patch.dict(os.environ, {"PATH": f"{self.bin}:{os.environ['PATH']}"}),
            mock.patch.object(config, "PENDING_JOURNAL_PATH", self.journal),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def fake(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/sh\n" + textwrap.dedent(body))
        path.chmod(0o755)

    def not_root(self):
        patcher = mock.patch.object(config, "is_root", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)


class Registry(Sandbox):
    def test_c1_live_schema_is_parsed(self):
        (pkg,) = registry.parse_registry_json(reg(entry("0freedoom")))
        self.assertEqual((pkg.name, pkg.share_code, pkg.maintainer, pkg.sha256), ("0freedoom", "DOOM", "Someone", "a" * 64))

    def test_c2_pending_and_missing_status_are_excluded(self):
        raw = reg(entry("cz-ok"), entry("cz-pending", "pending"), entry("cz-none", None))
        self.assertEqual([p.name for p in registry.parse_registry_json(raw)], ["cz-ok"])
        self.assertEqual(len(registry.parse_registry_json(raw, allow_unapproved=True)), 3)

    def test_l2_global_url(self):
        self.assertEqual(config.REGISTRY_GLOBAL_URL, "https://cardputer.cc/generated/registry.json")

    def test_m2_hostile_names_are_dropped(self):
        raw = reg(entry("../x"), entry("-o=APT::x"), entry("Good Name"), entry("cz-ok"))
        self.assertEqual([p.name for p in registry.parse_registry_json(raw)], ["cz-ok"])

    def _download(self, url="https://example.com/a.deb", sha=None, body=b"data"):
        pkg = StorePackage(name="cz-a", version="1", download_url=url, sha256=hashlib.sha256(b"data").hexdigest() if sha is None else sha)
        with mock.patch("urllib.request.urlopen", return_value=io.BytesIO(body)):
            return registry.download_package_deb(pkg, self.tmp / "dl")

    def test_m1_sha256_is_required_and_checked(self):
        self.assertIsNotNone(self._download()[0])
        self.assertIsNone(self._download(sha="")[0])
        self.assertIsNone(self._download(body=b"tampered")[0])

    def test_m1_only_https_downloads(self):
        self.assertIsNone(self._download(url="file:///etc/passwd")[0])
        self.assertIsNone(self._download(url="http://example.com/a.deb")[0])


class Locks(Sandbox):
    def holder(self, path):
        code = "import fcntl,sys,time\nf=open(sys.argv[1],'r+')\nfcntl.lockf(f,fcntl.LOCK_EX)\nprint(1,flush=True)\ntime.sleep(30)"
        proc = subprocess.Popen([sys.executable, "-c", code, str(path)], stdout=subprocess.PIPE)
        self.addCleanup(lambda: (proc.kill(), proc.wait(), proc.stdout.close()))
        proc.stdout.readline()

    def test_h1_lock_held_the_way_dpkg_holds_it_is_seen(self):
        lock = self.tmp / "lock"
        lock.touch()
        self.holder(lock)
        self.assertEqual(runner.is_apt_lock_held([lock]), lock)

    def test_c3_unopenable_lock_is_unknown_not_held(self):
        lock = self.tmp / "lock"
        lock.touch()
        with mock.patch("os.open", side_effect=PermissionError(13, "Permission denied")):
            self.assertIsNone(runner.is_apt_lock_held([lock]))


class Privilege(Sandbox):
    def test_h4_environment_survives_sudo_and_stdin_is_closed(self):
        # Like sudo's env_reset: drop the caller's environment.
        self.fake("sudo", '[ "$1" = -n ] && shift\nexec env -i PATH="$PATH" "$@"\n')
        self.fake("apt-get", 'case "$*" in *--simulate*) exit 0;; esac\necho "FRONTEND=$DEBIAN_FRONTEND RESTART=$NEEDRESTART_MODE"\nif read x; then echo GOT-INPUT; fi\n')
        self.not_root()
        lines = []
        runner.execute_batch({"cz-a": BatchAction.INSTALL}, log=lines.append, auto_clean=False)
        self.assertIn("FRONTEND=noninteractive RESTART=a", lines)
        self.assertNotIn("GOT-INPUT", lines)

    def test_progress_survives_sudo_closing_extra_descriptors(self):
        self.fake("sudo", '[ "$1" = -n ] && shift\nexec 3>&- 4>&- 5>&- 6>&- 7>&- 8>&- 9>&-\nexec "$@"\n')
        self.fake("apt-get", 'for a in "$@"; do case "$a" in *Status-Fd=*) fd=${a##*=};; esac; done\neval "echo pmstatus:cz-a:42.0:Unpacking >&$fd"\n')
        seen, lines = [], []
        rc, _, _ = runner.default_command_runner(["sudo", "-n", "apt-get", "install", "cz-a"], lines.append, seen.append, None)
        self.assertEqual(([u.percent for u in seen], rc), ([42.0], 0))
        self.assertFalse(any("pmstatus" in line for line in lines))

    def test_m7_sudo_ticket_is_kept_alive(self):
        log = self.tmp / "calls"
        self.fake("sudo", f'echo "$*" >> {log}\n')
        self.not_root()
        with runner.SudoKeepAlive(interval=0.05):
            time.sleep(0.3)
        self.assertGreaterEqual(log.read_text().splitlines().count("-n -v"), 2)


class Planning(Sandbox):
    def setUp(self):
        super().setUp()
        self.fake("apt-get", """
            case "$*" in
              *--simulate*)
                echo "Remv cz-gone [1.0]"
                echo "Remv cz-dependent [1.0]"
                echo "Inst cz-a (1.0 store [arm64])"
                echo "Inst libdep (2.0 store [arm64])"
                ;;
            esac
            """)
        self.fake("apt-cache", """
            printf 'Package: cz-a\\nVersion: 1.0\\nSize: 1048576\\n\\n'
            printf 'Package: libdep\\nVersion: 2.0\\nInstalled-Size: 102400\\nSize: 2097152\\n\\n'
            """)
        self.fake("dpkg-query", """
            printf 'cz-gone\\tinstall ok installed\\t1.0\\t2048\\n'
            printf 'cz-dependent\\tinstall ok installed\\t1.0\\t1024\\n'
            """)

    def check(self):
        return estimate_batch_disk_check({"cz-a": BatchAction.INSTALL, "cz-gone": BatchAction.REMOVE}, {}, use_apt_simulate=True)

    def test_h2_h3_dependencies_and_missing_sizes_are_counted(self):
        res = self.check()
        self.assertTrue(res.apt_simulated)
        # libdep 100 MiB, cz-a unknown = 3 x 1 MiB, minus 2 MiB and 1 MiB removed.
        self.assertEqual(res.net_delta_bytes, (100 + 3 - 2 - 1) * MIB)
        self.assertEqual(res.archive_bytes, 3 * MIB)

    def test_h6_removals_you_did_not_ask_for_are_listed(self):
        self.assertEqual(self.check().extra_removals, ["cz-dependent"])

    def test_h3_estimate_without_apt_is_not_zero(self):
        self.assertEqual(StorePackage(name="a", version="1", download_size_bytes=MIB).estimated_install_bytes, 3 * MIB)


class RemovalGuard(Sandbox):
    def run_remove(self, **kwargs):
        calls = []

        def fake(cmd, log, prog, cancel):
            calls.append(list(cmd))
            if "--simulate" in cmd:
                return 0, ["Remv cz-a [1.0]", "Remv cz-dependent [1.0]"], False
            return 0, ["OK"], False

        summary = runner.execute_batch({"cz-a": BatchAction.REMOVE}, cmd_runner=fake, **kwargs)
        return summary, [c for c in calls if "remove" in c and "--simulate" not in c]

    def test_h6_unapproved_removal_is_refused(self):
        summary, real = self.run_remove()
        self.assertEqual(real, [])
        self.assertIn("cz-dependent", summary.failed[0].message)

    def test_h6_approved_removal_runs(self):
        summary, real = self.run_remove(allowed_removals={"cz-dependent"})
        self.assertEqual(len(real), 1)
        self.assertTrue(summary.all_ok)


class Cancel(Sandbox):
    def run_cancelled(self, first_line):
        self.fake("apt-get", f'echo "{first_line}"\nsleep 1\necho finished\n')
        cancel = threading.Event()
        lines = []

        def log(line):
            lines.append(line)
            cancel.set()

        def progress(_):
            cancel.set()

        rc, _, cancelled = runner.default_command_runner(["apt-get", "install", "x"], log, progress, cancel)
        return rc, cancelled, lines

    def test_m5_download_can_be_cancelled(self):
        _, cancelled, lines = self.run_cancelled("Get:1 something")
        self.assertTrue(cancelled)
        self.assertNotIn("finished", lines)

    def test_m5_dpkg_is_never_interrupted(self):
        rc, cancelled, lines = self.run_cancelled("pmstatus:x:10.0:Unpacking x")
        self.assertEqual((rc, cancelled), (0, False))
        self.assertIn("finished", lines)

    def test_l4_ctrl_c_does_not_reach_apt(self):
        self.fake("apt-get", 'ps -o pgid= -p $$\n')
        _, lines, _ = runner.default_command_runner(["apt-get", "x"], None, None, None)
        self.assertNotEqual(int(lines[0]), os.getpgrp())

    def test_l4_cli_turns_ctrl_c_into_cancel(self):
        def interrupted(selections, **kwargs):
            os.kill(os.getpid(), signal.SIGINT)
            time.sleep(0.1)
            self.assertTrue(kwargs["cancel_event"].is_set())
            return runner.TransactionSummary(cancelled=True)

        with mock.patch.object(cli, "execute_batch", interrupted), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["--demo", "--install", "cz-wifi-scanner"]), 1)


@unittest.skipUnless(os.environ.get("CZ_TEST_APT") and os.geteuid() == 0, "installs a real package: set CZ_TEST_APT=1 in a throwaway system")
class RealApt(Sandbox):
    def test_setup_scripts_keep_their_output_while_progress_is_read(self):
        root = self.tmp / "pkg"
        (root / "DEBIAN").mkdir(parents=True)
        (root / "DEBIAN" / "control").write_text("Package: cz-test-script\nVersion: 1\nArchitecture: all\nMaintainer: t\nDescription: t\n")
        script = root / "DEBIAN" / "postinst"
        script.write_text("#!/bin/sh\nset -e\necho from-postinst\n")
        script.chmod(0o755)
        deb = self.tmp / "cz-test-script.deb"
        subprocess.run(["dpkg-deb", "-b", str(root), str(deb)], check=True, capture_output=True)
        self.addCleanup(subprocess.run, ["dpkg", "-P", "cz-test-script"], capture_output=True)
        for extra in ([], ["-o=Dpkg::Use-Pty=0"]):
            lines, seen = [], []
            rc, _, _ = runner.default_command_runner(["apt-get", "-y", *extra, "install", str(deb)], lines.append, seen.append, None)
            self.assertEqual(rc, 0, lines)
            self.assertIn("from-postinst", lines)
            self.assertTrue(seen, "no progress reported")
            subprocess.run(["dpkg", "-P", "cz-test-script"], capture_output=True)


class Sync(Sandbox):
    def test_m3_failed_download_is_not_success(self):
        source = self.tmp / "cz.list"
        self.fake("apt-get", 'echo "Err:1 https://example.com stable InRelease"\necho "W: Failed to fetch https://example.com"\nexit 0\n')
        ok, _ = repo.sync_store_repo(source_file=source)
        self.assertFalse(ok)


class Journal(Sandbox):
    PKGS = {n: StorePackage(name=n, version="1.0") for n in ("cz-a", "cz-b", "cz-c")}

    def write(self, names):
        journal.write_pending_journal({n: BatchAction.INSTALL for n in names}, self.PKGS, installed_map={})

    def entries(self):
        return sorted(e["package"] for e in json.loads(self.journal.read_text())["entries"])

    def test_m4_unfinished_actions_stay_recorded(self):
        self.write(["cz-a", "cz-b"])
        report = journal.reconcile_pending_journal(installed_map={"cz-a": ("1.0", 1)}, half_configured=[])
        self.assertEqual(report.remaining_actions, {"cz-b": BatchAction.INSTALL})
        self.assertEqual(self.entries(), ["cz-b"])

    def test_m4_another_batch_does_not_lose_them(self):
        self.write(["cz-b"])
        self.write(["cz-c"])
        journal.finish_pending_journal(["cz-c"])
        self.assertEqual(self.entries(), ["cz-b"])

    def test_m4_half_configured_packages_are_reported(self):
        self.fake("dpkg-query", "printf 'cz-b\\tinstall ok half-configured\\t1.0\\t1\\n'\n")
        self.write(["cz-b"])
        self.assertEqual(journal.reconcile_pending_journal().half_configured, ["cz-b"])

    def test_m4_a_second_instance_cannot_run_or_clear(self):
        self.write(["cz-b"])
        with journal.batch_lock() as mine:
            self.assertTrue(mine)
            code = "import sys; from pathlib import Path; from cz_batch_store import journal as j\n" \
                   "p=Path(sys.argv[1])\nwith j.batch_lock(p) as ok: print(ok)\n" \
                   "print(j.reconcile_pending_journal(installed_map={'cz-b':('1.0',1)}, half_configured=[], journal_path=p).had_pending)"
            out = subprocess.run([sys.executable, "-c", code, str(self.journal)], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(out.stdout.split(), ["False", "False"], out.stderr)
        self.assertEqual(self.entries(), ["cz-b"])


    def test_m4_cancelling_during_download_leaves_nothing_pending(self):
        cancel = threading.Event()
        cancel.set()
        pkg = StorePackage(name="cz-a", version="1", download_url="https://example.com/a.deb")
        summary = runner.execute_batch(
            {"cz-a": BatchAction.INSTALL}, packages_by_name={"cz-a": pkg}, source_mode=SourceMode.REGISTRY_GLOBAL,
            cancel_event=cancel, cmd_runner=lambda *a: (0, [], False),
        )
        self.assertTrue(summary.cancelled)
        self.assertFalse(self.journal.exists())


class Screen(Sandbox):
    def test_m6_worker_crash_reaches_the_summary(self):
        app = FramebufferStoreApp(demo_mode=True)
        app.selections = {"cz-wifi-scanner": BatchAction.INSTALL}
        with mock.patch("cz_batch_store.fbui.execute_batch", side_effect=ValueError("boom")):
            app._start_batch_worker()
            app._worker_thread.join(5)
        self.assertEqual(app.mode, "SUMMARY")
        self.assertIn("boom", app.last_summary.failed[0].message)

    def test_l1_idle_screen_is_not_redrawn(self):
        app = FramebufferStoreApp(demo_mode=True)
        self.assertTrue(app.take_redraw())
        self.assertFalse(app.take_redraw())
        app.handle_key("DOWN")
        self.assertTrue(app.take_redraw())


class CommandLine(Sandbox):
    def cli(self, *argv, catalog, plan_extra=()):
        ran = []
        out, err = io.StringIO(), io.StringIO()

        def execute(selections, **kwargs):
            ran.append((selections, kwargs))
            return runner.TransactionSummary()

        from cz_batch_store.models import DiskCheckResult
        check = DiskCheckResult(10**10, 10**10, 0, projected_free_bytes=10**10, extra_removals=list(plan_extra))
        with mock.patch.object(cli, "load_store_packages", return_value=catalog), \
                mock.patch.object(cli, "execute_batch", execute), \
                mock.patch.object(cli, "estimate_batch_disk_check", return_value=check), \
                mock.patch.object(cli, "ensure_sudo", return_value=True), \
                mock.patch.object(config, "CACHE_DIR", self.tmp), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(list(argv))
        return rc, ran, out.getvalue() + err.getvalue()

    def test_h5_share_codes_work_with_the_apt_source(self):
        (self.tmp / "registry_global.json").write_text(reg(entry("0freedoom")))
        rc, ran, out = self.cli("--share-codes", "DOOM", "--dry-run", catalog=[StorePackage(name="0freedoom", version="1.0")])
        self.assertEqual((rc, list(ran[0][0])), (0, ["0freedoom"]), out)

    def test_h6_cli_needs_allow_removals(self):
        catalog = [StorePackage(name="cz-a", version="1.0", state=PackageState.INSTALLED)]
        with mock.patch("cz_batch_store.cli.annotate_package_states", lambda p: p):
            rc, ran, out = self.cli("--remove", "cz-a", catalog=catalog, plan_extra=["cz-dependent"])
            self.assertEqual((rc, ran), (2, []))
            self.assertIn("cz-dependent", out)
            rc, ran, _ = self.cli("--remove", "cz-a", "--allow-removals", catalog=catalog, plan_extra=["cz-dependent"])
            self.assertEqual(ran[0][1]["allowed_removals"], {"cz-dependent"})


class Packaging(Sandbox):
    def build(self):
        subprocess.run(["bash", str(ROOT / "packaging" / "build_deb.sh"), str(self.tmp)], check=True, capture_output=True)
        return self.tmp / f"cz-batch-store_{__version__}_arm64.deb"

    def test_l3_package_version_and_sudo_dependency(self):
        self.assertEqual(json.loads((ROOT / "app-builder.json").read_text())["version"], __version__)
        fields = subprocess.run(["dpkg-deb", "-f", str(self.build()), "Version", "Depends"], capture_output=True, text=True).stdout
        self.assertIn(f"Version: {__version__}", fields)
        self.assertIn("sudo", fields)

    def test_store_only_allows_these_install_locations(self):
        listing = subprocess.run(["dpkg-deb", "--fsys-tarfile", str(self.build())], capture_output=True, check=True).stdout
        import tarfile
        with tarfile.open(fileobj=io.BytesIO(listing)) as tar:
            files = [m.name.removeprefix("./") for m in tar.getmembers() if not m.isdir()]
        allowed = ("usr/bin/cz-batch-store", "usr/lib/cz-batch-store/", "usr/share/APPLaunch/", "usr/share/doc/")
        self.assertEqual([f for f in files if not f.startswith(allowed)], [])

    def test_package_and_listing_are_gpl(self):
        out = self.tmp / "root"
        subprocess.run(["dpkg-deb", "-x", str(self.build()), str(out)], check=True)
        notice = (out / "usr/share/doc/cz-batch-store/copyright").read_text()
        self.assertIn("GPL-3.0-or-later", notice)
        self.assertIn("Copyright: 2026 Konstantinos Kourtis", notice)
        self.assertEqual(json.loads((ROOT / "app-builder.json").read_text())["store"]["author"]["display_name"], "Konstantinos Kourtis")
        self.assertIn("/usr/share/common-licenses/GPL-3", notice)
        self.assertIn("GNU GENERAL PUBLIC LICENSE", (ROOT / "LICENSE").read_text())
        self.assertEqual(json.loads((ROOT / "app-builder.json").read_text())["store"]["license"], "GPL-3.0-or-later")

    def test_store_listing_is_complete(self):
        import struct
        store = json.loads((ROOT / "app-builder.json").read_text())["store"]
        for key in ("summary", "categories", "license", "author", "share_code", "permissions"):
            self.assertTrue(store.get(key), key)
        self.assertLessEqual(len(store["summary"]), 80)
        self.assertRegex(store["share_code"], r"^[A-Z0-9]{4}$")
        size = lambda rel: struct.unpack(">II", (ROOT / rel).read_bytes()[16:24])
        self.assertEqual(size(store["icon"]), (256, 256))
        self.assertTrue(store["screenshots"])
        for shot in store["screenshots"]:
            self.assertEqual(size(shot), (320, 170), shot)


if __name__ == "__main__":
    unittest.main()
