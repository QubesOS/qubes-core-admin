#
# The Qubes OS Project, https://www.qubes-os.org/
#
# Copyright (C) 2015-2016  Joanna Rutkowska <joanna@invisiblethingslab.com>
# Copyright (C) 2015-2016  Wojtek Porczyk <woju@invisiblethingslab.com>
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

"""PCI passthrough tests, using the system qubesd through the Admin API, with
the admin_app and make_vm fixtures of qubesadmin.tests.integ.

They need a PCI device that no qube uses, set in QUBES_TEST_PCIDEV, for example
00_1f.6. The tests make the short Admin API calls directly, blocking the event
loop.
"""

import os
import subprocess
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

if TYPE_CHECKING:
    from qubesadmin.device_protocol import DeviceAssignment, DeviceInfo
    from qubesadmin.tests.integ import AsyncQubes, AsyncVM, MakeVM

# pylint: disable=redefined-outer-name


def _lspci_name(dev: "DeviceInfo") -> str:
    """Return the vendor and product of a device, which end its line in lspci
    output.
    """
    # the description of qubesd (lspci's class name first) is not in the
    # Admin API, which has its own
    return "{} {}".format(dev.vendor, dev.product)


class PCIEnv:
    """The test qube (HVM, halted) and the PCI device under test"""

    def __init__(
        self,
        vm: "AsyncVM",
        dev: "DeviceInfo",
        assignment: "DeviceAssignment",
    ) -> None:
        self.vm = vm
        self.dev = dev
        self.assignment = assignment
        self.dev_col = vm.devices["pci"]
        self.lspci_name = _lspci_name(dev)

    def assert_device_is(
        self, *, attached: bool, assigned: bool, required: bool
    ) -> None:
        """Check that the device is attached, assigned and required as given,
        and dedicated when attached or assigned.
        """
        if required:
            assert assigned
        dev_col = self.dev_col
        assert attached == (self.dev in dev_col.get_attached_devices())
        assert assigned == (self.dev in dev_col.get_assigned_devices())
        assert required == (
            self.dev in dev_col.get_assigned_devices(required_only=True)
        )
        dedicated = assigned or attached
        assert dedicated == (self.dev in dev_col.get_dedicated_devices())

    def attach_manual(self) -> None:
        """Attach the device in manual mode, bypassing the checks of the
        client, since what qubesd does is under test"""
        assignment = self.assignment.clone(mode="manual")
        self.vm.qubesd_call(
            None,
            "admin.vm.device.pci.Attach",
            assignment.repr_for_qarg,
            assignment.serialize(),
        )

    async def lspci(self) -> str:
        """Return the lspci output of the test qube."""
        stdout, _ = await self.vm.run_for_stdio("lspci")
        return stdout.decode()


@pytest_asyncio.fixture(loop_scope="session")
async def pci(
    admin_app: "AsyncQubes",
    make_vm: "MakeVM",
) -> PCIEnv:
    """A :py:class:`PCIEnv` for the device QUBES_TEST_PCIDEV"""
    import qubesadmin.device_protocol

    pcidev = os.environ["QUBES_TEST_PCIDEV"]
    dev = admin_app.domains["dom0"].devices["pci"][pcidev]
    if isinstance(dev, qubesadmin.device_protocol.UnknownDevice):
        pytest.skip("Specified device {} does not exists".format(pcidev))
    vm = await make_vm("vm", virt_mode="hvm")
    return PCIEnv(
        vm,
        dev,
        qubesadmin.device_protocol.DeviceAssignment(dev, mode="required"),
    )


@pytest.mark.skipif(
    not os.environ.get("QUBES_TEST_PCIDEV"),
    reason="QUBES_TEST_PCIDEV not set",
)
class TC_00_Devices_PCI:
    __test__ = True

    @pytest.mark.xfail(
        strict=True,
        reason="lspci and qubesd name or number some devices differently",
    )
    def test_000_list(self, admin_app: "AsyncQubes") -> None:
        """the PCI devices of dom0 are those of lspci"""
        p = subprocess.run(["lspci"], stdout=subprocess.PIPE, check=True)
        # get a dict: BDF -> description
        actual_devices = dict(
            l.split(" (")[0].split(" ", 1)
            for l in p.stdout.decode().splitlines()
        )
        dom0 = admin_app.domains["dom0"]
        for dev in dom0.devices["pci"]:
            lspci_ident = dev.port_id.replace("_", ":")
            assert dev.devclass == "pci"
            assert dev.backend_domain == dom0
            assert lspci_ident in actual_devices
            assert actual_devices[lspci_ident].endswith(_lspci_name(dev))
            actual_devices.pop(lspci_ident)

        if actual_devices:
            pytest.fail(
                "Not all devices listed, missing: {}".format(actual_devices)
            )

    async def test_010_assign_offline(self, pci: PCIEnv) -> None:
        """a device assigned to a halted qube is attached at its start"""
        pci.assert_device_is(attached=False, assigned=False, required=False)

        pci.dev_col.assign(pci.assignment)
        pci.assert_device_is(attached=False, assigned=True, required=True)

        await pci.vm.start()
        pci.assert_device_is(attached=True, assigned=True, required=True)

        assert pci.lspci_name in await pci.lspci()

    async def test_011_attach_offline_temp_fail(self, pci: PCIEnv) -> None:
        """attach to a halted qube: refused as unsupported, not as halted"""
        import qubesadmin.exc

        pci.assert_device_is(attached=False, assigned=False, required=False)
        with pytest.raises(qubesadmin.exc.QubesValueError):
            pci.attach_manual()
        pci.assert_device_is(attached=False, assigned=False, required=False)

    async def test_020_assign_online(self, pci: PCIEnv) -> None:
        """assigning a device to a running qube does not attach it"""
        await pci.vm.start()
        pci.assert_device_is(attached=False, assigned=False, required=False)

        pci.dev_col.assign(pci.assignment)
        pci.assert_device_is(attached=False, assigned=True, required=True)

        assert pci.lspci_name not in await pci.lspci()

    async def test_021_persist_detach_online_fail(self, pci: PCIEnv) -> None:
        """a required device cannot be detached from a running qube"""
        import qubesadmin.exc

        pci.assert_device_is(attached=False, assigned=False, required=False)
        pci.dev_col.assign(pci.assignment)
        await pci.vm.start()
        with pytest.raises(qubesadmin.exc.QubesVMNotHaltedError):
            pci.dev_col.detach(pci.assignment)
        pci.assert_device_is(attached=True, assigned=True, required=True)

    async def test_030_assign_unassign_offline(self, pci: PCIEnv) -> None:
        """assign and unassign a device of a halted qube"""
        pci.assert_device_is(attached=False, assigned=False, required=False)

        pci.dev_col.assign(pci.assignment)
        pci.assert_device_is(attached=False, assigned=True, required=True)

        pci.dev_col.unassign(pci.assignment)
        pci.assert_device_is(attached=False, assigned=False, required=False)

    async def test_031_attach_online_refused(self, pci: PCIEnv) -> None:
        """PCI devices cannot be attached to a running qube"""
        import qubesadmin.exc

        await pci.vm.start()
        with pytest.raises(qubesadmin.exc.QubesValueError):
            pci.attach_manual()
        pci.assert_device_is(attached=False, assigned=False, required=False)

    async def test_032_unassign_detach_online(self, pci: PCIEnv) -> None:
        """a device unassigned from a running qube can be detached"""
        # Fails in a nested Xen test system: `xl pci-list` of the qube is
        # empty (the device is under its stubdomain), so qubesd skips the
        # detach. Bring it up in the PR discussion.
        pci.dev_col.assign(pci.assignment)
        await pci.vm.start()
        pci.dev_col.unassign(pci.assignment)
        pci.assert_device_is(attached=True, assigned=False, required=False)

        pci.dev_col.detach(pci.assignment)
        pci.assert_device_is(attached=False, assigned=False, required=False)

        assert pci.lspci_name not in await pci.lspci()
