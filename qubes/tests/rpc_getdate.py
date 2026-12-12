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

import importlib.machinery
import importlib.util
import os
import sys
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
    Tests for qubes-rpc/qubes.GetDate.

    The clockvm is a mock with only the attributes the script may use.
    """

    def setUp(self):
        super().setUp()
        self.clockvm = mock.Mock(spec=["name", "is_running", "run_service"])
        self.clockvm.name = "sys-net"
        self.clockvm.is_running.return_value = True
        qubesadmin = mock.Mock()
        qubesadmin.Qubes.return_value.clockvm = self.clockvm
        patcher = mock.patch.dict(sys.modules, {"qubesadmin": qubesadmin})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_000_getdate_dom0_clockvm(self):
        self.clockvm.name = "dom0"
        script = load_script("qubes-rpc/qubes.GetDate")
        with (
            mock.patch.object(sys, "argv", ["qubes.GetDate", "nanoseconds"]),
            mock.patch("os.execve") as execve,
        ):
            script.main(sys.argv)
        execve.assert_called_once()
        self.assertEqual(execve.call_args[0][1], ("date", "-u", "-Ins"))
        self.clockvm.run_service.assert_not_called()
