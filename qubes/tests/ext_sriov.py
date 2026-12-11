# -*- encoding: utf-8 -*-
#
# The Qubes OS Project, https://www.qubes-os.org/
#
# Copyright (C) 2026  Laszlo Zrubecz <mail@zrubi.hu>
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

import asyncio
import os
import tempfile
from unittest import mock

import qubes.device_protocol
import qubes.exc
import qubes.ext.sriov
import qubes.tests
import qubes.vm
from qubes.device_protocol import (
    AssignmentMode,
    DeviceAssignment,
    DeviceInfo,
    Port,
)

VF_DEVICE_ID = "0x8086:0x7d55::p030000"


class FakePCI:
    """Device collection of a qube, only what the extension uses."""

    def __init__(self, assigned=(), attached=()):
        self.assigned = list(assigned)
        self.attached = list(attached)

    def get_assigned_devices(self, required_only=False):
        # pylint: disable=unused-argument
        return list(self.assigned)

    def get_attached_devices(self):
        return list(self.attached)

    async def assign(self, assignment):
        # Like DeviceCollection.assign(): the assignment is added before the
        # first suspension point.
        self.assigned.append(assignment)
        await asyncio.sleep(0)


class FakeBackendPCI:
    """PCI devices exposed by dom0."""

    def __init__(self, dom0):
        self.dom0 = dom0

    def __getitem__(self, port_id):
        port = Port(self.dom0, port_id, "pci")
        return DeviceInfo(port, device_id=VF_DEVICE_ID)


class FakeVM:
    def __init__(self, app, name, qid, pci=None, template=None, features=None):
        # pylint: disable=too-many-arguments,too-many-positional-arguments
        self.app = app
        self.name = name
        self.qid = qid
        self.devices = {"pci": pci or FakePCI()}
        self.template = template
        self.features = features or {}
        self.log = mock.Mock()


class FakeApp:
    def __init__(self):
        self.domains = []


def write(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="ascii") as f_out:
        f_out.write(content)


class TC_00_Helpers(qubes.tests.QubesTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.sysfs = tmp.name
        patcher = mock.patch("qubes.utils.SYSFS_BASE", self.sysfs)
        patcher.start()
        self.addCleanup(patcher.stop)

        # a root bus is enough for qubes.utils.sbdf_to_path()
        os.makedirs(os.path.join(self.sysfs, "devices", "pci0000:00"))
        # physical function, not a virtual function
        self.add_device("0000:00:02.0", "8086", "7d55")
        # virtual functions of that device, created out of order
        for function in (3, 1, 2):
            self.add_device(f"0000:00:02.{function}", "8086", "7d55", vf=True)
        # virtual function of something else
        self.add_device("0000:00:03.1", "8086", "1234", vf=True)
        self.add_device("0000:00:03.2", "10de", "7d55", vf=True)

    def add_device(self, sbdf, vendor, device, vf=False):
        path = os.path.join(self.sysfs, "bus", "pci", "devices", sbdf)
        write(os.path.join(path, "vendor"), f"0x{vendor}\n")
        write(os.path.join(path, "device"), f"0x{device}\n")
        if vf:
            write(os.path.join(path, "physfn"), "")

    def test_000_parse_selector(self):
        self.assertEqual(
            qubes.ext.sriov.parse_selector("8086:7d55"), ("8086", "7d55")
        )
        self.assertEqual(
            qubes.ext.sriov.parse_selector("10DE:7D55"), ("10de", "7d55")
        )
        for value in ("", "8086", "8086:7d5", "0x8086:0x7d55", "8086:7d55\n"):
            with self.subTest(value=value):
                with self.assertRaises(qubes.exc.QubesValueError):
                    qubes.ext.sriov.parse_selector(value)

    def test_010_find_virtual_functions(self):
        find = qubes.ext.sriov.find_virtual_functions
        # sorted, without the physical function
        self.assertEqual(
            find("8086", "7d55"), ["00_02.1", "00_02.2", "00_02.3"]
        )
        # other vendor or device ID
        self.assertEqual(find("8086", "1234"), ["00_03.1"])
        self.assertEqual(find("10de", "7d55"), ["00_03.2"])
        self.assertEqual(find("8086", "ffff"), [])

    def test_011_find_virtual_functions_skips_bad_entries(self):
        # not resolvable to a device path, and unreadable vendor file
        self.add_device("0000:7f:00.1", "8086", "7d55", vf=True)
        self.add_device("0000:00:04.1", "zz", "7d55", vf=True)
        os.remove(
            os.path.join(
                self.sysfs, "bus", "pci", "devices", "0000:00:02.3", "vendor"
            )
        )
        self.assertEqual(
            qubes.ext.sriov.find_virtual_functions("8086", "7d55"),
            ["00_02.1", "00_02.2"],
        )


class TC_10_InUse(qubes.tests.QubesTestCase):
    def setUp(self):
        super().setUp()
        self.app = FakeApp()
        self.dom0 = FakeVM(self.app, "dom0", 0)
        self.qube = FakeVM(self.app, "work", 1)
        self.app.domains = [self.dom0, self.qube]

    def assignment(self, port_id, device_id=VF_DEVICE_ID, mode="required"):
        return DeviceAssignment(
            qubes.device_protocol.VirtualDevice(
                Port(self.dom0, port_id, "pci"), device_id
            ),
            mode=mode,
        )

    def in_use(self, port_id="00_02.1"):
        return qubes.ext.sriov.is_in_use(self.app, port_id, "8086", "7d55")

    def test_000_assigned(self):
        self.assertFalse(self.in_use())
        self.qube.devices["pci"].assigned.append(self.assignment("00_02.2"))
        self.assertFalse(self.in_use())
        self.assertTrue(self.in_use("00_02.2"))

    def test_001_attached(self):
        self.qube.devices["pci"].attached.append(
            self.assignment("00_02.1", mode="manual")
        )
        self.assertTrue(self.in_use())

    def test_002_assigned_any_port(self):
        self.qube.devices["pci"].assigned.append(
            self.assignment("*", "0x8086:0x1234::p030000")
        )
        self.assertFalse(self.in_use())
        self.qube.devices["pci"].assigned.append(self.assignment("*"))
        self.assertTrue(self.in_use())

    def test_003_dom0_is_skipped(self):
        self.dom0.devices["pci"].assigned.append(self.assignment("00_02.1"))
        self.assertFalse(self.in_use())


class TC_20_Extension(qubes.tests.QubesTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.sysfs = tmp.name
        patcher = mock.patch("qubes.utils.SYSFS_BASE", self.sysfs)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.makedirs(os.path.join(self.sysfs, "devices", "pci0000:00"))
        for function in (1, 2):
            path = os.path.join(
                self.sysfs, "bus", "pci", "devices", f"0000:00:02.{function}"
            )
            write(os.path.join(path, "vendor"), "0x8086\n")
            write(os.path.join(path, "device"), "0x7d55\n")
            write(os.path.join(path, "physfn"), "")

        self.app = FakeApp()
        self.dom0 = FakeVM(self.app, "dom0", 0)
        self.dom0.devices["pci"] = FakeBackendPCI(self.dom0)
        self.template = FakeVM(
            self.app, "gpu-dvm", 10, features={"sriov-pool": "8086:7d55"}
        )
        self.holder = FakeVM(self.app, "holder", 11)
        self.app.domains = [self.dom0, self.holder, self.template]
        self.ext = qubes.ext.sriov.SRIOVPoolExtension()

    def test_900_handler_registered(self):
        # gen_disposable() fires this event, see qubes.tests.vm.dispvm
        self.assertIn(
            self.ext.on_domain_dispvm_created,
            qubes.vm.LocalVM.__handlers__["domain-dispvm-created"],
        )

    def new_dispvm(self, name="disp1"):
        dispvm = FakeVM(self.app, name, 100, template=self.template)
        self.app.domains.append(dispvm)
        return dispvm

    def fire(self, dispvm):
        self.loop.run_until_complete(
            self.ext.on_domain_dispvm_created(
                dispvm, "domain-dispvm-created", preload=False
            )
        )

    def hold(self, port_id):
        self.holder.devices["pci"].assigned.append(
            DeviceAssignment(
                qubes.device_protocol.VirtualDevice(
                    Port(self.dom0, port_id, "pci"), VF_DEVICE_ID
                ),
                mode="required",
            )
        )

    def assigned_ports(self, dispvm):
        return [a.port_id for a in dispvm.devices["pci"].assigned]

    def test_000_assign_first_free(self):
        dispvm = self.new_dispvm()
        self.fire(dispvm)
        self.assertEqual(self.assigned_ports(dispvm), ["00_02.1"])
        assignment = dispvm.devices["pci"].assigned[0]
        self.assertEqual(assignment.mode, AssignmentMode.REQUIRED)
        self.assertEqual(assignment.device_id, VF_DEVICE_ID)
        self.assertIs(assignment.backend_domain, self.dom0)

    def test_001_skip_held(self):
        self.hold("00_02.1")
        dispvm = self.new_dispvm()
        self.fire(dispvm)
        self.assertEqual(self.assigned_ports(dispvm), ["00_02.2"])

    def test_002_no_free(self):
        self.hold("00_02.1")
        self.hold("00_02.2")
        dispvm = self.new_dispvm()
        with self.assertRaisesRegex(
            qubes.exc.QubesException,
            "No free SR-IOV virtual function 8086:7d55 .* gpu-dvm",
        ):
            self.fire(dispvm)
        self.assertEqual(self.assigned_ports(dispvm), [])

    def test_003_invalid_selector(self):
        self.template.features["sriov-pool"] = "gpu"
        dispvm = self.new_dispvm()
        with self.assertRaises(qubes.exc.QubesValueError):
            self.fire(dispvm)
        self.assertEqual(self.assigned_ports(dispvm), [])

    def test_004_feature_not_set(self):
        for value in (None, ""):
            with self.subTest(value=value):
                if value is None:
                    self.template.features.pop("sriov-pool", None)
                else:
                    self.template.features["sriov-pool"] = value
                dispvm = self.new_dispvm()
                self.fire(dispvm)
                self.assertEqual(self.assigned_ports(dispvm), [])

    def test_010_disposables_at_the_same_time(self):
        first = self.new_dispvm("disp1")
        second = self.new_dispvm("disp2")
        self.loop.run_until_complete(
            asyncio.gather(
                self.ext.on_domain_dispvm_created(first, "event"),
                self.ext.on_domain_dispvm_created(second, "event"),
            )
        )
        ports = self.assigned_ports(first) + self.assigned_ports(second)
        self.assertCountEqual(ports, ["00_02.1", "00_02.2"])
