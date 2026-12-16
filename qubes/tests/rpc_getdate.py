#
# The Qubes OS Project, https://www.qubes-os.org/
#
# Copyright (C) 2026 faycalbaklouti
#                       <133955468+faycalbaklouti@users.noreply.github.com>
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

import importlib.machinery
import importlib.util
import os
import signal
import subprocess
import sys
import unittest
from unittest import mock

import qubes.tests

# the scripts are next to the qubes package only in a source tree
SOURCE_DIR = os.path.join(os.path.dirname(__file__), "../..")


@unittest.skipUnless(
    os.path.isfile(os.path.join(SOURCE_DIR, "qubes-rpc/qubes.GetDate")),
    "outside the source tree",
)
class TC_00_GetDate(qubes.tests.QubesTestCase):
    """Tests for qubes-rpc/qubes.GetDate and qvm-tools/qvm-sync-clock."""

    def setUp(self):
        super().setUp()
        self.clockvm = mock.Mock()
        qubesadmin = mock.Mock()
        qubesadmin.Qubes.return_value.clockvm = self.clockvm
        patcher = mock.patch.dict(sys.modules, {"qubesadmin": qubesadmin})
        patcher.start()
        self.addCleanup(patcher.stop)

    def load_script(self, relpath):
        path = os.path.join(SOURCE_DIR, relpath)
        loader = importlib.machinery.SourceFileLoader("script", path)
        script = importlib.util.module_from_spec(
            importlib.util.spec_from_loader("script", loader)
        )
        loader.exec_module(script)
        script.CLOCKVM_TIMEOUT = 0.1
        return script

    def answer(self, command, **kwargs):
        proc = subprocess.Popen(command, **kwargs)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        self.clockvm.run_service.return_value = proc
        return proc

    def test_000_getdate_clockvm_timeout(self):
        script = self.load_script("qubes-rpc/qubes.GetDate")
        proc = self.answer(["sleep", "30"])
        with (
            mock.patch.object(sys, "argv", ["qubes.GetDate"]),
            self.assertRaises(SystemExit) as raised,
        ):
            script.main(sys.argv)
        self.assertEqual(raised.exception.code, 1)
        self.assertEqual(proc.returncode, -signal.SIGKILL)

    def test_001_sync_clock_clockvm_timeout(self):
        script = self.load_script("qvm-tools/qvm-sync-clock")
        proc = self.answer(
            ["sh", "-c", "date -u -Iseconds; exec sleep 30"],
            stdout=subprocess.PIPE,
        )
        with (
            mock.patch.dict(os.environ),
            mock.patch("os.geteuid", return_value=0),
            mock.patch("subprocess.check_call") as mock_check_call,
            self.assertRaises(SystemExit) as raised,
        ):
            script.main()
        self.assertEqual(raised.exception.code, 1)
        self.assertEqual(proc.returncode, -signal.SIGKILL)
        mock_check_call.assert_not_called()
