#
# The Qubes OS Project, https://www.qubes-os.org/
#
# This library is free software; you can redistribute it and/or
# modify it under the terms of the GNU Lesser General Public
# License as published by the Free Software Foundation; either
# version 2.1 of the License, or (at your option) any later version.
#
# This library is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU
# Lesser General Public License for more details.
#
# You should have received a copy of the GNU Lesser General Public
# License along with this library; if not, see <https://www.gnu.org/licenses/>.
#

import fcntl
import importlib.machinery
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from unittest import mock

import qubes.tests


def load_script(relpath):
    path = os.path.join(os.path.dirname(__file__), "../..", relpath)
    loader = importlib.machinery.SourceFileLoader("script", path)
    module = importlib.util.module_from_spec(
        importlib.util.spec_from_loader("script", loader)
    )
    loader.exec_module(module)
    return module


class TC_00_GetDate(qubes.tests.QubesTestCase):
    """
    Tests for qubes-rpc/qubes.GetDate and qvm-tools/qvm-sync-clock.

    The clockvm is a mock with only the attributes the scripts may use, and
    the clockvm's answer is a real process.
    """

    def setUp(self):
        super().setUp()
        self.tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmpdir)
        self.clockvm = mock.Mock(spec=["name", "is_running", "run_service"])
        self.clockvm.name = "sys-net"
        self.clockvm.is_running.return_value = True
        qubesadmin = mock.Mock()
        qubesadmin.Qubes.return_value.clockvm = self.clockvm
        patcher = mock.patch.dict(sys.modules, {"qubesadmin": qubesadmin})
        patcher.start()
        self.addCleanup(patcher.stop)

    def answer(self, cmd, **kwargs):
        proc = subprocess.Popen(cmd, **kwargs)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        return proc

    def getdate(self):
        script = load_script("qubes-rpc/qubes.GetDate")
        script.LOCK_PATH = os.path.join(self.tmpdir, "lock")
        script.CLOCKVM_TIMEOUT = 0.3
        return script

    def test_000_getdate_dom0_clockvm(self):
        self.clockvm.name = "dom0"
        script = self.getdate()
        with (
            mock.patch.object(sys, "argv", ["qubes.GetDate", "nanoseconds"]),
            mock.patch("os.execve") as execve,
        ):
            script.main(sys.argv)
        execve.assert_called_once()
        self.assertEqual(execve.call_args[0][1], ("date", "-u", "-Ins"))
        self.clockvm.run_service.assert_not_called()

    def test_001_getdate_clockvm_timeout(self):
        proc = self.answer(["sleep", "5"])
        self.clockvm.run_service.return_value = proc
        script = self.getdate()
        start = time.monotonic()
        with (
            mock.patch.object(sys, "argv", ["qubes.GetDate"]),
            self.assertRaises(SystemExit),
        ):
            script.main(sys.argv)
        self.assertLess(time.monotonic() - start, 2)
        self.assertIsNotNone(proc.poll())

    def test_002_getdate_one_request_at_a_time(self):
        # waiting for another request does not count as clockvm time
        script = self.getdate()
        called = []

        def run_service(*_args, **_kwargs):
            called.append(time.monotonic())
            return self.answer(["true"])

        self.clockvm.run_service.side_effect = run_service
        with open(script.LOCK_PATH, "wb") as other:
            fcntl.flock(other, fcntl.LOCK_EX)
            released = time.monotonic() + 0.6
            threading.Timer(0.6, other.close).start()
            with mock.patch.object(sys, "argv", ["qubes.GetDate"]):
                script.main(sys.argv)
        self.assertEqual(len(called), 1)
        self.assertGreaterEqual(called[0], released)

    def test_010_sync_clock_clockvm_timeout(self):
        proc = self.answer(["sleep", "5"], stdout=subprocess.PIPE)
        self.clockvm.run_service.return_value = proc
        script = load_script("qvm-tools/qvm-sync-clock")
        script.CLOCKVM_TIMEOUT = 0.3
        start = time.monotonic()
        with (
            mock.patch("os.geteuid", return_value=0),
            mock.patch("subprocess.check_call") as check_call,
            mock.patch("sys.stderr"),
            self.assertRaises(SystemExit),
        ):
            script.main()
        self.assertLess(time.monotonic() - start, 2)
        check_call.assert_not_called()
