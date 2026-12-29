from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cz_batch_store import cli, config, fbui, profiles, repo, repos  # noqa: E402
from cz_batch_store.models import BatchAction, PackageState, StorePackage  # noqa: E402

KEY = "-----BEGIN PGP PUBLIC KEY BLOCK-----\n\nabc\n-----END PGP PUBLIC KEY BLOCK-----\n"


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.etc = self.tmp / "apt"
        (self.etc / "sources.list.d").mkdir(parents=True)
        (self.etc / "sources.list").write_text("deb http://deb.debian.org/debian trixie main\n")
        for patch in (mock.patch.object(repos, "APT_ETC", self.etc), mock.patch.object(repos, "REPOS_FILE", self.tmp / "repos.json")):
            patch.start()
            self.addCleanup(patch.stop)

    def lab(self, **kw):
        values = dict(name="lab", url="https://apt.example.org/cz", key=KEY)
        values.update(kw)
        return repos.Repo(**values)


class Adding(Base):
    def test_signed_repo_writes_source_key_and_low_priority_pin(self):
        repos.add_repo(self.lab())
        source = (self.etc / "sources.list.d/cz-batch-store-lab.list").read_text()
        keyring = self.etc / "keyrings/cz-batch-store-lab.asc"
        self.assertIn(f"deb [signed-by={keyring}] https://apt.example.org/cz stable main", source)
        self.assertEqual(keyring.read_text(), KEY)
        self.assertEqual((self.etc / "preferences.d/cz-batch-store-lab.pref").read_text(),
                         'Package: *\nPin: origin "apt.example.org"\nPin-Priority: 100\n')
        self.assertEqual(repos.load_repos(), [self.lab()])

    def test_unsigned_must_be_asked_for(self):
        with self.assertRaisesRegex(ValueError, "key"):
            repos.add_repo(self.lab(key=""))
        repos.add_repo(self.lab(key="", trusted=True))
        self.assertIn("[trusted=yes]", (self.etc / "sources.list.d/cz-batch-store-lab.list").read_text())

    def test_unsafe_values_are_refused_and_nothing_is_written(self):
        bad = [dict(name="../x"), dict(name="official"), dict(url="http://apt.example.org"), dict(url="ftp://x.org/a"),
               dict(url="https://x.org/a\ndeb https://evil stable main"), dict(url="https://x.org/a b"),
               dict(suite="stable main"), dict(component="m]"), dict(key="not a key"),
               dict(url="https://deb.debian.org/debian"),  # would demote Debian's own packages
               dict(url="https://cardputer-zero-repo.oss-cn-shenzhen.aliyuncs.com/packages")]
        for values in bad:
            with self.assertRaises(ValueError, msg=values):
                repos.add_repo(self.lab(**values))
        self.assertEqual(list((self.etc / "sources.list.d").iterdir()), [])
        self.assertEqual(repos.load_repos(), [])

    def test_remove_takes_everything_back(self):
        repos.add_repo(self.lab())
        repos.remove_repo("lab")
        left = [p for p in self.etc.rglob("*") if "cz-batch-store" in p.name]
        self.assertEqual((left, repos.load_repos()), ([], []))


class CommandLine(Base):
    def test_a_repo_that_will_not_sync_is_not_left_behind(self):
        with mock.patch.object(cli, "ensure_sudo", return_value=True), mock.patch.object(repo, "sync_source", return_value=(False, "bad signature")):
            out = io.StringIO()
            with redirect_stdout(out), redirect_stderr(out):
                code = cli.main(["--add-repo", "lab", "https://apt.example.org/cz", "--unsigned"])
        self.assertEqual((code, repos.load_repos()), (1, []))
        self.assertIn("bad signature", out.getvalue())


class Catalog(Base):
    def stanza(self, name, version):
        return f"Package: {name}\nVersion: {version}\nArchitecture: arm64\nDescription: t\n\n"

    def test_extra_repo_apps_are_listed_and_cannot_shadow_the_store(self):
        repos.add_repo(self.lab())
        lists = self.tmp / "lists"
        lists.mkdir()
        (lists / f"{config.REPO_LIST_HOST_PREFIX}_dists_stable_main_binary-arm64_Packages").write_text(self.stanza("cz-a", "1.0"))
        (lists / "apt.example.org_cz_dists_stable_main_binary-arm64_Packages").write_text(self.stanza("cz-a", "9.0") + self.stanza("cz-lab", "2.0"))
        (lists / "gone.example.org_dists_stable_main_binary-arm64_Packages").write_text(self.stanza("cz-old", "1.0"))
        got = {p.name: (p.version, p.repo) for p in repo.load_store_packages(lists)}
        self.assertEqual(got, {"cz-a": ("1.0", ""), "cz-lab": ("2.0", "lab")})


class SetupFile(Base):
    def packages(self):
        return [StorePackage(name="cz-a", version="1", state=PackageState.INSTALLED),
                StorePackage(name="cz-lab", version="1", repo="lab", state=PackageState.UPGRADABLE),
                StorePackage(name="cz-no", version="1")]

    def test_export_records_repos_and_installed_apps(self):
        repos.add_repo(self.lab())
        count, path = profiles.export_installed_store_apps(self.packages(), self.tmp / "setup.json")
        data = json.loads(path.read_text())
        self.assertEqual(count, 2)
        self.assertEqual(data["apps"], [{"name": "cz-a", "repo": "official"}, {"name": "cz-lab", "repo": "lab"}])
        self.assertEqual(profiles.repos_in_file(path), [self.lab()])

    def test_import_never_swaps_in_another_source(self):
        path = self.tmp / "setup.json"
        path.write_text(json.dumps({"version": 1, "repos": [], "apps": [{"name": "cz-a", "repo": "official"}, {"name": "cz-lab", "repo": "official"}]}))
        catalog = {p.name: p for p in self.packages()}
        catalog["cz-a"].state = catalog["cz-lab"].state = PackageState.AVAILABLE
        selections, _, missing = profiles.plan_import_selections(path, catalog)
        self.assertEqual((selections, missing), ({"cz-a": BatchAction.INSTALL}, ["cz-lab"]))

    def test_a_damaged_or_hostile_file_is_refused(self):
        path = self.tmp / "setup.json"
        for text in ("{", "[]", '{"repos": [{"name": "../x", "url": "https://a.org", "trusted": true}]}', '{"apps": "x"}'):
            path.write_text(text)
            with self.assertRaises(ValueError, msg=text):
                profiles.repos_in_file(path)
                profiles.parse_profile_file(path)

    def test_command_line_adds_a_files_repos_only_when_allowed(self):
        path = self.tmp / "setup.json"
        path.write_text(json.dumps({"version": 1, "repos": [vars(self.lab())], "apps": []}))
        with mock.patch.object(cli, "_load_catalog", return_value=[]), mock.patch.object(cli, "reconcile_pending_journal") as journal, \
                mock.patch.object(cli, "sync_store_repo", return_value=(True, "ok")), mock.patch.object(cli, "ensure_sudo", return_value=True):
            journal.return_value.had_pending = False
            out = io.StringIO()
            with redirect_stdout(out), redirect_stderr(out):
                cli.main(["--import", str(path)])
            self.assertEqual(repos.load_repos(), [])
            self.assertIn("https://apt.example.org/cz", out.getvalue())
            self.assertIn("--add-repos", out.getvalue())
            with redirect_stdout(out), redirect_stderr(out):
                cli.main(["--import", str(path), "--add-repos"])
            self.assertEqual(repos.load_repos(), [self.lab()])


class Screens(Base):
    def app(self):
        app = fbui.FramebufferStoreApp(demo_mode=True)
        app.packages[0].repo = "lab"
        app.drawn = []
        real = app.canvas.draw_text
        app.canvas.draw_text = lambda x, y, text, *a, **k: (app.drawn.append(text), real(x, y, text, *a, **k))
        return app

    def text(self, app):
        app.drawn.clear()
        app.render()
        return " ".join(app.drawn)

    def test_third_party_apps_are_marked_before_installing_and_in_details(self):
        app = self.app()
        app.selections[app.packages[0].name] = BatchAction.INSTALL
        app.handle_key("x")
        self.assertIn("<lab>", self.text(app))
        app.mode, app.cursor = "DETAIL", 0
        self.assertIn("Repo: lab", self.text(app))

    def test_e_and_i_use_the_setup_file_and_fall_back_to_the_old_list(self):
        new, old = self.tmp / "setup.json", self.tmp / "installed-apps.txt"
        with mock.patch.object(fbui, "DEFAULT_EXPORT_PATH", new), mock.patch.object(fbui, "LEGACY_EXPORT_PATH", old):
            app = self.app()
            app.handle_key("i")
            self.assertEqual(app.status_msg, "No saved profile")
            wanted = next(p for p in app.packages if p.state == PackageState.AVAILABLE and not p.repo)
            old.write_text(wanted.name + "\n")
            app.handle_key("i")
            self.assertEqual(list(app.selections), [wanted.name])
            app.handle_key("e")
            self.assertIn("apps", json.loads(new.read_text()))
            new.write_text("{")
            app.handle_key("i")
            self.assertIn("Bad", app.status_msg)


class OnDevice(Base):
    def app(self, sudo=False):
        app = fbui.FramebufferStoreApp(demo_mode=True)
        app.demo_mode = False
        app._needs_sudo_auth = lambda: sudo
        app.drawn = []
        real = app.canvas.draw_text
        app.canvas.draw_text = lambda x, y, text, *a, **k: (app.drawn.append(text), real(x, y, text, *a, **k))
        for patch in (mock.patch.object(repo, "sync_source", return_value=self.synced), mock.patch.object(fbui, "load_store_packages", return_value=[])):
            patch.start()
            self.addCleanup(patch.stop)
        return app

    synced = (True, "ok")

    def keys(self, app, *keys):
        for key in keys:
            app.handle_key(key)
        if app._worker_thread:
            app._worker_thread.join(5)

    def type(self, app, text):
        for ch in text:
            app.shift_held = ch in ":_" or ch.isupper()
            self.keys(app, {":": ";", "_": "-", " ": "SPACE"}.get(ch, ch.lower()))
        app.shift_held = False

    def screen(self, app):
        app.drawn.clear()
        app.render()
        return " ".join(app.drawn)

    def fill(self, app, name="lab", address="apt.example.org/cz"):
        self.keys(app, "r", "a")
        self.type(app, name)
        self.keys(app, "ENTER")
        self.type(app, address)  # "https://" is already there

    def test_r_opens_the_list_and_every_key_types_in_the_form(self):
        app = self.app()
        self.keys(app, "r")
        self.assertIn("No repositories", self.screen(app))
        self.keys(app, "a")
        self.type(app, "a4qjk")
        self.assertEqual((app.mode, app.repo_form["Name"]), ("REPOADD", "a4qjk"))
        self.keys(app, "ESC")
        self.assertEqual(app.mode, "REPOS")
        self.keys(app, "ESC")
        self.assertEqual(app.mode, "LIST")

    def test_adding_a_signed_repo(self):
        key = self.tmp / "k.asc"
        key.write_text(KEY)
        app = self.app()
        self.fill(app)
        self.keys(app, "ENTER")
        app.repo_form["Key"] = str(key)
        self.keys(app, "ENTER", "ENTER", "ENTER")  # key, suite, component
        self.assertEqual(repos.load_repos(), [self.lab()])
        self.assertEqual(app.mode, "REPOS")
        self.assertIn("Added lab", self.screen(app))

    def test_no_key_needs_a_yes_to_unsigned(self):
        app = self.app()
        self.fill(app)
        self.keys(app, "ENTER", "ENTER", "ENTER", "ENTER")
        self.assertEqual((app.mode, repos.load_repos()), ("REPOUNSIGNED", []))
        self.assertIn("root", self.screen(app))
        self.keys(app, "ENTER")  # Enter alone must not accept the risk
        self.assertEqual(repos.load_repos(), [])
        self.keys(app, "y")
        self.assertEqual(repos.load_repos(), [self.lab(key="", trusted=True)])

    def test_a_mistake_keeps_the_form_and_says_why(self):
        app = self.app()
        self.fill(app, name="official")
        self.keys(app, "ENTER", "ENTER", "ENTER", "ENTER")
        self.assertEqual(app.mode, "REPOADD")
        self.assertIn("official", self.screen(app))

    def test_a_repo_that_will_not_sync_is_rolled_back(self):
        self.synced = (False, "bad signature")
        app = self.app()
        self.fill(app)
        self.keys(app, "ENTER", "ENTER", "ENTER", "ENTER", "y")
        self.assertEqual(repos.load_repos(), [])
        self.assertIn("bad signature", self.screen(app))

    def test_the_password_is_asked_for_before_anything_changes(self):
        app = self.app(sudo=True)
        self.fill(app)
        self.keys(app, "ENTER", "ENTER", "ENTER", "ENTER", "y")
        self.assertEqual((app.mode, repos.load_repos()), ("AUTH", []))
        with mock.patch.object(fbui, "authenticate_sudo_password", return_value=True):
            self.keys(app, "p", "w", "ENTER")
        self.assertEqual(len(repos.load_repos()), 1)

    def test_removing_asks_first(self):
        repos.add_repo(self.lab())
        app = self.app()
        self.keys(app, "r", "d", "n")
        self.assertEqual(len(repos.load_repos()), 1)
        self.keys(app, "d", "y")
        self.assertEqual((repos.load_repos(), app.mode), ([], "REPOS"))


@unittest.skipUnless(os.environ.get("CZ_TEST_APT") and os.geteuid() == 0, "touches the real apt: set CZ_TEST_APT=1 in a throwaway system")
class RealAptRepo(unittest.TestCase):
    def test_apt_syncs_the_repo_and_keeps_it_below_debian(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            index = root / "dists/stable/main/binary-amd64"
            index.mkdir(parents=True)
            arch = subprocess.run(["dpkg", "--print-architecture"], capture_output=True, text=True).stdout.strip()
            index = root / f"dists/stable/main/binary-{arch}"
            index.mkdir(parents=True, exist_ok=True)
            (index / "Packages").write_text(f"Package: cz-test-extra\nVersion: 1.0\nArchitecture: all\nFilename: x.deb\nSize: 1\nDescription: t\n")
            handler = partial(SimpleHTTPRequestHandler, directory=tmp)
            handler.log_message = lambda *a: None
            server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
            Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.shutdown)
            with mock.patch.object(repos, "REPOS_FILE", root / "repos.json"), \
                    mock.patch.dict(os.environ, {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}):
                extra = repos.Repo(name="cz-test", url=f"http://127.0.0.1:{server.server_port}", trusted=True)
                repos.add_repo(extra)
                try:
                    ok, message = repo.sync_source(repos.source_file(extra))
                    self.assertTrue(ok, message)
                    found = {p.name: p.repo for p in repo.load_store_packages()}
                    self.assertEqual(found.get("cz-test-extra"), "cz-test")
                    policy = subprocess.run(["apt-cache", "policy", "cz-test-extra"], capture_output=True, text=True).stdout
                    self.assertIn(" 100 http://127.0.0.1", policy)
                finally:
                    repos.remove_repo("cz-test")


if __name__ == "__main__":
    unittest.main()
