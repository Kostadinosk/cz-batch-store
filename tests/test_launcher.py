import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cz_batch_store.models import BatchAction
from cz_batch_store.runner import execute_batch


class LauncherRestartTest(unittest.TestCase):
    """Many Store apps restart APPLaunch when installed, which would kill us as its child."""

    def test_the_launcher_cannot_be_restarted_while_a_batch_runs(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, XDG_RUNTIME_DIR=tmp):
            dropin = Path(tmp) / "systemd/user/APPLaunch.service.d/50-cz-batch-store.conf"
            seen = []

            def runner(cmd, log, progress, cancel):
                if "--simulate" not in cmd and "install" in cmd:
                    seen.append(dropin.read_text() if dropin.exists() else "")
                return 0, [], False

            summary = execute_batch(
                {"demo": BatchAction.INSTALL}, cmd_runner=runner, journal_path=Path(tmp) / "journal.json"
            )
            self.assertTrue(summary.all_ok)
            self.assertEqual(seen, ["[Unit]\nRefuseManualStop=yes\n"])
            self.assertFalse(dropin.exists(), "the launcher must be restartable again afterwards")


if __name__ == "__main__":
    unittest.main()
