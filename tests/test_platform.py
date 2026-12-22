import _stubs  # noqa: F401  (installs stand-ins for optional heavy modules)

_stubs.install()

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import Mock, patch

from kestrel.platform import approvals, locking, os_name, paths


class PathsPerOS(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {}, clear=False)
        self.env.start()
        for key in ("KESTREL_STATE_DIR", "KESTREL_DATA_DIR", "XDG_DATA_HOME", "LOCALAPPDATA"):
            os.environ.pop(key, None)
        self.addCleanup(self.env.stop)

    def test_os_name(self):
        self.assertEqual([os_name(p) for p in ("darwin", "win32", "linux", "freebsd14")],
                         ["darwin", "windows", "linux", "linux"])

    def test_macos_keeps_library_data_dir(self):
        self.assertEqual(paths.data_root("darwin"), Path("~/Library/Application Support/Kestrel").expanduser())
        self.assertEqual(paths.state_root("darwin"), Path("~/.local/share/kestrel").expanduser())

    def test_linux_uses_xdg(self):
        self.assertEqual(paths.data_root("linux"), Path("~/.local/share/kestrel").expanduser())
        os.environ["XDG_DATA_HOME"] = "/xdg"
        self.assertEqual(paths.data_root("linux"), Path("/xdg/kestrel"))

    def test_windows_uses_localappdata(self):
        os.environ["LOCALAPPDATA"] = "/appdata/Local"
        self.assertEqual(paths.state_root("windows"), Path("/appdata/Local/Kestrel"))
        self.assertEqual(paths.data_root("windows"), Path("/appdata/Local/Kestrel"))

    def test_env_overrides_win_everywhere(self):
        os.environ["KESTREL_STATE_DIR"] = "/s"
        os.environ["KESTREL_DATA_DIR"] = "/d"
        for system in ("darwin", "linux", "windows"):
            self.assertEqual(paths.state_root(system), Path("/s"))
            self.assertEqual(paths.data_root(system), Path("/d"))

    def test_state_module_delegates(self):
        from kestrel import state

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"KESTREL_STATE_DIR": tmp}):
            self.assertEqual(state.state_root(), Path(tmp))


@unittest.skipIf(sys.platform == "win32", "uses fcntl")
class LockingPosix(unittest.TestCase):
    def test_second_handle_is_refused_until_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.lock"
            with open(path, "a+") as first, open(path, "a+") as second:
                locking.lock_exclusive(first)
                with self.assertRaises(BlockingIOError):
                    locking.lock_exclusive(second)
                locking.unlock(first)
                locking.lock_exclusive(second)
                locking.unlock(second)

    def test_device_lock_is_exclusive(self):
        from kestrel.state import device_lock

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"KESTREL_STATE_DIR": tmp}):
            with device_lock():
                with self.assertRaises(BlockingIOError):
                    with device_lock():
                        self.fail("second holder must not enter")
            with device_lock():
                pass


class LockingWindows(unittest.TestCase):
    def fake_msvcrt(self):
        mod = types.ModuleType("msvcrt")
        mod.LK_NBLCK, mod.LK_UNLCK = 2, 0
        mod.held = False

        def locking_fn(fd, mode, nbytes):
            if mode == mod.LK_NBLCK:
                if mod.held:
                    raise OSError(36, "locked")
                mod.held = True
            else:
                mod.held = False

        mod.locking = locking_fn
        return mod

    def test_msvcrt_path_maps_error_to_blockingioerror(self):
        mod = self.fake_msvcrt()
        handle = Mock()
        with patch.dict(sys.modules, {"msvcrt": mod}):
            locking.lock_exclusive(handle, platform="win32")
            with self.assertRaises(BlockingIOError):
                locking.lock_exclusive(handle, platform="win32")
            locking.unlock(handle, platform="win32")
            locking.lock_exclusive(handle, platform="win32")
        self.assertTrue(issubclass(BlockingIOError, OSError))


class ApprovalsFailClosed(unittest.TestCase):
    def test_windows_denies_without_powershell(self):
        with patch("kestrel.platform.approvals.shutil.which", return_value=None):
            self.assertFalse(approvals.confirm_windows("m"))

    def test_windows_approves_only_on_exact_answer(self):
        ok = Mock(returncode=0, stdout=b"Approve once\n")
        for result, expected in ((ok, True), (Mock(returncode=0, stdout=b"Deny\n"), False),
                                 (Mock(returncode=1, stdout=b"Approve once\n"), False),
                                 (Mock(returncode=0, stdout=b"yes"), False)):
            with patch("kestrel.platform.approvals.shutil.which", return_value="powershell"), \
                 patch("kestrel.platform.approvals.subprocess.run", return_value=result):
                self.assertIs(approvals.confirm_windows("m"), expected)

    def test_windows_denies_on_timeout_and_error(self):
        for exc in (subprocess.TimeoutExpired("p", 1), OSError("boom")):
            with patch("kestrel.platform.approvals.shutil.which", return_value="powershell"), \
                 patch("kestrel.platform.approvals.subprocess.run", side_effect=exc):
                self.assertFalse(approvals.confirm_windows("m"))

    def test_linux_denies_without_any_backend(self):
        with patch("kestrel.platform.approvals.linux_backend", return_value=None):
            self.assertFalse(approvals.confirm_linux("m"))

    def test_linux_zenity_exit_codes(self):
        for code, expected in ((0, True), (1, False), (5, False), (255, False)):
            with patch("kestrel.platform.approvals.linux_backend", return_value="zenity"), \
                 patch("kestrel.platform.approvals.shutil.which", return_value="/usr/bin/zenity"), \
                 patch("kestrel.platform.approvals.subprocess.run", return_value=Mock(returncode=code, stderr="")):
                self.assertIs(approvals.confirm_linux("m"), expected)

    def test_linux_zenity_escapes_markup_and_denies_on_timeout(self):
        with patch("kestrel.platform.approvals.linux_backend", return_value="zenity"), \
             patch("kestrel.platform.approvals.shutil.which", return_value="/usr/bin/zenity"), \
             patch("kestrel.platform.approvals.subprocess.run", return_value=Mock(returncode=0, stderr="")) as run:
            approvals.confirm_linux("a <b> & c")
            self.assertIn("a &lt;b&gt; &amp; c", run.call_args.args[0])
        with patch("kestrel.platform.approvals.linux_backend", return_value="kdialog"), \
             patch("kestrel.platform.approvals.shutil.which", return_value="/usr/bin/kdialog"), \
             patch("kestrel.platform.approvals.subprocess.run", side_effect=subprocess.TimeoutExpired("k", 45)):
            self.assertFalse(approvals.confirm_linux("m"))

    def test_linux_without_display_or_tty_has_no_backend(self):
        with patch.dict(os.environ, {}, clear=True), \
             patch("kestrel.platform.approvals.os.path.exists", return_value=False):
            self.assertIsNone(approvals.linux_backend())

    def test_terminal_denies_when_tty_missing(self):
        with patch("kestrel.platform.approvals.os.open", side_effect=OSError):
            self.assertFalse(approvals._terminal("m"))

    def test_unknown_system_and_exceptions_deny(self):
        self.assertFalse(approvals.confirm("m", system="plan9"))
        with patch("kestrel.platform.approvals.confirm_linux", side_effect=RuntimeError):
            self.assertFalse(approvals.confirm("m", system="linux"))


class ConsentModes(unittest.TestCase):
    record = Mock(summary="Tap Send", content=None, target=None, reason="consequential_control")

    def test_modes_include_native(self):
        from kestrel.consent import APPROVAL_MODES

        self.assertEqual(set(APPROVAL_MODES), {"mac", "native", "client", "none"})

    def test_native_and_mac_modes_use_adapter_off_macos(self):
        from kestrel import consent

        with patch.object(sys, "platform", "linux"), \
             patch("kestrel.platform.approvals.confirm", return_value=True) as adapter:
            self.assertTrue(consent.confirm_native(self.record))
            self.assertTrue(consent.confirm_on_mac(self.record))
            self.assertEqual(adapter.call_count, 2)

    def test_native_denies_on_adapter_error(self):
        from kestrel import consent

        with patch.object(sys, "platform", "linux"), patch("kestrel.platform.approvals.confirm", side_effect=RuntimeError):
            self.assertFalse(consent.confirm_native(self.record))
            self.assertFalse(consent.confirm_on_mac(self.record))

    def test_mcp_policy_native(self):
        from kestrel.consent import confirm_native
        from kestrel.mcp_server import MCPServer

        server = MCPServer(Mock(), confirm=confirm_native)
        self.assertEqual(server.approval_route(), "native")
        self.assertIn("desktop dialog", server.instructions())


if __name__ == "__main__":
    unittest.main()
