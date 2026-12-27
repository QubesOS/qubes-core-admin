# vim: fileencoding=utf-8
#
# The Qubes OS Project, https://www.qubes-os.org/
#
# Copyright (C) 2018
#                   Marek Marczykowski-Górecki <marmarek@invisiblethingslab.com>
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
import asyncio
import os
import subprocess
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio

import qubes
import qubes.device_protocol
import qubes.devices
import qubes.tests
import qubes.vm.adminvm
from qubes.device_protocol import DeviceInfo
from qubes.tests.plugin import PrivateQubesd
from qubes.vm.adminvm import AdminVM
from qubes.vm.qubesvm import QubesVM

IMG_PATH = "/tmp/test.img"
MOUNT_POINT = "/tmp/test-dir"

# Type alias for a qube that exposes block devices: dom0 (an AdminVM) or any
# other qube (a QubesVM)
_BlockBackend = AdminVM | QubesVM
# Type alias for what the attach tests work with: the backend qube, the
# frontend qube, and the block device of the backend that they attach to the
# frontend
_AttachSetup = tuple[QubesVM, QubesVM, DeviceInfo]


@pytest_asyncio.fixture(loop_scope="session")
async def list_vm(
    private_qubesd: PrivateQubesd, template: str | None
) -> AsyncIterator[_BlockBackend]:
    """The qube whose block devices are listed: a new AppVM of the template, or
    dom0"""
    app = private_qubesd.app
    if template is None:
        yield app.domains[0]
        if os.path.exists(MOUNT_POINT):
            subprocess.call(["sudo", "umount", MOUNT_POINT])
            subprocess.call(["sudo", "rmdir", MOUNT_POINT])
        if os.path.exists("/dev/mapper/test-dm"):
            subprocess.call(["sudo", "dmsetup", "remove", "test-dm"])
        if os.path.exists(IMG_PATH):
            loopdev = subprocess.check_output(["losetup", "-j", IMG_PATH])
            for dev in loopdev.decode().splitlines():
                subprocess.call(["sudo", "losetup", "-d", dev.split(":")[0]])
            subprocess.call(["sudo", "rm", "-f", IMG_PATH])
        return
    private_qubesd.init_default_template(template)
    vm = app.add_new_vm(
        "AppVM", label="red", name=private_qubesd.make_vm_name("vm")
    )
    await vm.create_on_disk()
    app.save()
    await vm.start()
    yield vm


async def run_script(
    vm: _BlockBackend, script: str, user: str = "user"
) -> None:
    """Run script in vm as user, through a local shell if vm is dom0."""
    if isinstance(vm, qubes.vm.adminvm.AdminVM):
        if user == "user":
            cmd = ["sh", "-c", script]
        elif user == "root":
            cmd = ["sudo", "sh", "-c", script]
        proc = await asyncio.create_subprocess_exec(*cmd)
        returncode = await proc.wait()
        if returncode != 0:
            raise subprocess.CalledProcessError(returncode, cmd)
    else:
        await vm.run_for_stdio(script, user=user)


def skip_in_dom0(template: str | None) -> None:
    """Skip the test when it runs in dom0, where loop devices are excluded."""
    if template is None:
        pytest.skip("loop devices excluded in dom0")


@pytest.mark.include_dom0
class TC_00_List:
    __test__ = True

    async def test_000_list_loop(
        self, list_vm: _BlockBackend, template: str | None
    ) -> None:
        skip_in_dom0(template)
        await run_script(
            list_vm,
            # add sbin in Debian/Whonix for mkfs.ext4
            "PATH=$PATH:/usr/sbin;"
            "set -e;"
            "truncate -s 128M {path}; "
            "losetup -f {path}; "
            "udevadm settle".format(path=IMG_PATH),
            user="root",
        )

        dev_list = list(list_vm.devices["block"])
        found = False
        for dev in dev_list:
            if dev.serial == IMG_PATH:
                assert dev.port_id.startswith("loop")
                assert dev.mode == "w"
                assert dev.size == 1024 * 1024 * 128
                found = True

        assert found, "Device {} not found in {!r}".format(IMG_PATH, dev_list)

    async def test_001_list_loop_mounted(
        self, list_vm: _BlockBackend, template: str | None
    ) -> None:
        skip_in_dom0(template)
        await run_script(
            list_vm,
            # add sbin in Debian/Whonix for mkfs.ext4
            "PATH=$PATH:/usr/sbin;"
            "set -e;"
            "truncate -s 128M {path}; "
            "mkfs.ext4 -q -F {path}; "
            "mkdir -p {mntdir}; "
            "mount {path} {mntdir} -o loop; "
            "udevadm settle".format(path=IMG_PATH, mntdir=MOUNT_POINT),
            user="root",
        )

        for dev in list(list_vm.devices["block"]):
            assert (
                dev.serial != IMG_PATH
            ), "Device {} ({}) should not be listed because is mounted".format(
                dev, IMG_PATH
            )

    async def test_010_list_dm(self, list_vm: _BlockBackend) -> None:
        await run_script(
            list_vm,
            # add sbin in Debian/Whonix for mkfs.ext4
            "PATH=$PATH:/usr/sbin;"
            "set -e;"
            "truncate -s 128M {path}; "
            "loopdev=`losetup -f`; "
            "losetup $loopdev {path}; "
            'dmsetup create test-dm --table "0 262144 linear $(cat '
            '/sys/block/$(basename $loopdev)/dev) 0";'
            "udevadm settle".format(path=IMG_PATH),
            user="root",
        )

        dev_list = list(list_vm.devices["block"])
        found = False
        for dev in dev_list:
            if dev.port_id.startswith("loop"):
                assert dev.serial != IMG_PATH, (
                    "Device {} ({}) should not be listed as it is used in "
                    "device-mapper".format(dev, IMG_PATH)
                )
            elif dev.serial == "test-dm":
                assert dev.mode == "w"
                assert dev.size == 1024 * 1024 * 128
                found = True

        assert found, "Device {} not found in {!r}".format("test-dm", dev_list)

    async def test_011_list_dm_mounted(self, list_vm: _BlockBackend) -> None:
        await run_script(
            list_vm,
            # add sbin in Debian/Whonix for mkfs.ext4
            "PATH=$PATH:/usr/sbin;"
            "set -e;"
            "truncate -s 128M {path}; "
            "loopdev=`losetup -f`; "
            "losetup $loopdev {path}; "
            'dmsetup create test-dm --table "0 262144 linear $(cat '
            '/sys/block/$(basename $loopdev)/dev) 0";'
            "mkfs.ext4 -q -F /dev/mapper/test-dm;"
            "mkdir -p {mntdir};"
            "mount /dev/mapper/test-dm {mntdir};"
            "udevadm settle".format(path=IMG_PATH, mntdir=MOUNT_POINT),
            user="root",
        )

        for dev in list(list_vm.devices["block"]):
            if dev.port_id.startswith("loop"):
                assert dev.serial != IMG_PATH, (
                    "Device {} ({}) should not be listed as it is used in "
                    "device-mapper".format(dev, IMG_PATH)
                )
            else:
                assert dev.serial != "test-dm", (
                    "Device {} ({}) should not be listed as it is "
                    "mounted".format(dev, "test-dm")
                )

    async def test_012_list_dm_delayed(self, list_vm: _BlockBackend) -> None:
        await run_script(
            list_vm,
            # add sbin in Debian/Whonix for mkfs.ext4
            "PATH=$PATH:/usr/sbin;"
            "set -e;"
            "truncate -s 128M {path}; "
            "loopdev=`losetup -f`; "
            "losetup $loopdev {path}; "
            "udevadm settle; "
            'dmsetup create test-dm --table "0 262144 linear $(cat '
            '/sys/block/$(basename $loopdev)/dev) 0";'
            "udevadm settle".format(path=IMG_PATH),
            user="root",
        )

        dev_list = list(list_vm.devices["block"])
        found = False
        for dev in dev_list:
            if dev.port_id.startswith("loop"):
                assert dev.serial != IMG_PATH, (
                    "Device {} ({}) should not be listed as it is used in "
                    "device-mapper".format(dev, IMG_PATH)
                )
            elif dev.serial == "test-dm":
                assert dev.mode == "w"
                assert dev.size == 1024 * 1024 * 128
                found = True

        assert found, "Device {} not found in {!r}".format("test-dm", dev_list)

    async def test_013_list_dm_removed(
        self, list_vm: _BlockBackend, template: str | None
    ) -> None:
        skip_in_dom0(template)
        await run_script(
            list_vm,
            # add sbin in Debian/Whonix for mkfs.ext4
            "PATH=$PATH:/usr/sbin;"
            "set -e;"
            "truncate -s 128M {path}; "
            "loopdev=`losetup -f`; "
            "losetup $loopdev {path}; "
            'dmsetup create test-dm --table "0 262144 linear $(cat '
            '/sys/block/$(basename $loopdev)/dev) 0";'
            "udevadm settle;"
            "dmsetup remove test-dm;"
            "udevadm settle".format(path=IMG_PATH),
            user="root",
        )

        dev_list = list(list_vm.devices["block"])
        found = False
        for dev in dev_list:
            if dev.serial == IMG_PATH:
                assert dev.port_id.startswith("loop")
                assert dev.mode == "w"
                assert dev.size == 1024 * 1024 * 128
                found = True

        assert found, "Device {} not found in {!r}".format(IMG_PATH, dev_list)

    async def test_020_list_loop_partition(
        self, list_vm: _BlockBackend, template: str | None
    ) -> None:
        skip_in_dom0(template)
        await run_script(
            list_vm,
            # add sbin in Debian/Whonix for mkfs.ext4
            "PATH=$PATH:/usr/sbin;"
            "set -e;"
            "truncate -s 128M {path}; "
            "echo ,,L | sfdisk {path};"
            "loopdev=`losetup -f`; "
            "losetup -P $loopdev {path}; "
            "blockdev --rereadpt $loopdev; "
            "udevadm settle".format(path=IMG_PATH),
            user="root",
        )

        dev_list = list(list_vm.devices["block"])
        found = False
        for dev in dev_list:
            if dev.serial == IMG_PATH:
                assert dev.port_id.startswith("loop")
                assert dev.mode == "w"
                assert dev.size == 1024 * 1024 * 128
                assert dev.port_id + "p1" in [d.port_id for d in dev_list]
                found = True

        assert found, "Device {} not found in {!r}".format(IMG_PATH, dev_list)

    async def test_021_list_loop_partition_mounted(
        self, list_vm: _BlockBackend, template: str | None
    ) -> None:
        skip_in_dom0(template)
        await run_script(
            list_vm,
            # add sbin in Debian/Whonix for mkfs.ext4
            "PATH=$PATH:/usr/sbin;"
            "set -e;"
            "truncate -s 128M {path}; "
            "echo ,,L | sfdisk {path};"
            "loopdev=`losetup -f`; "
            "losetup -P $loopdev {path}; "
            "blockdev --rereadpt $loopdev; "
            "mkfs.ext4 -q -F ${{loopdev}}p1; "
            "mkdir -p {mntdir}; "
            "mount ${{loopdev}}p1 {mntdir}; "
            "udevadm settle".format(path=IMG_PATH, mntdir=MOUNT_POINT),
            user="root",
        )

        for dev in list(list_vm.devices["block"]):
            assert dev.serial != IMG_PATH, (
                "Device {} ({}) should not be listed because its "
                "partition is mounted".format(dev, IMG_PATH)
            )
            # FIXME: risky assumption that only tests create partitioned
            # loop devices
            assert not (
                dev.port_id.startswith("loop") and dev.port_id.endswith("p1")
            ), "Device {} ({}) should not be listed because is mounted".format(
                dev, IMG_PATH
            )


@pytest_asyncio.fixture(loop_scope="session")
async def attach_vms(
    private_qubesd: PrivateQubesd, template: str
) -> AsyncIterator[_AttachSetup]:
    """Running backend and frontend AppVMs of the template, and the block
    device of a loop device in the backend"""
    app = private_qubesd.app
    private_qubesd.init_default_template(template)
    backend = app.add_new_vm(
        "AppVM", label="red", name=private_qubesd.make_vm_name("back")
    )
    await backend.create_on_disk()
    frontend = app.add_new_vm(
        "AppVM", label="red", name=private_qubesd.make_vm_name("front")
    )
    await frontend.create_on_disk()
    app.save()
    results = await asyncio.gather(
        backend.start(), frontend.start(), return_exceptions=True
    )
    if any(isinstance(e, Exception) for e in results):
        pytest.fail("Failed to start some VM: {!r}".format(results))
    await backend.run_for_stdio(
        # add sbin in Debian/Whonix for mkfs.ext4
        "PATH=$PATH:/usr/sbin;"
        "set -e;"
        "truncate -s 128M {path}; "
        "losetup -f {path}; "
        "udevadm settle".format(path=IMG_PATH),
        user="root",
    )
    for dev in list(backend.devices["block"]):
        if dev.serial == IMG_PATH:
            device = dev
            break
    else:
        pytest.fail(
            "Device for {} in {} not found".format(IMG_PATH, backend.name)
        )
    yield backend, frontend, device


class TC_10_Attach:
    """Tests of block device attachment between two qubes."""

    __test__ = True

    async def test_000_attach_reattach(
        self,
        attach_vms: _AttachSetup,
        subtests: "pytest.Subtests",
    ) -> None:
        """Test that a block device shows up in the frontend when attached, goes
        away when detached and comes back when attached again.
        """
        backend, frontend, device = attach_vms
        ass = qubes.device_protocol.DeviceAssignment(
            qubes.device_protocol.VirtualDevice(
                qubes.device_protocol.Port(backend, device.port_id, "block")
            )
        )
        with subtests.test(msg="attach"):
            await frontend.devices["block"].attach(ass)
            await asyncio.sleep(2)

            # may raise CalledProcessError
            await frontend.run_for_stdio("ls /dev/xvdi")

        with subtests.test(msg="detach"):
            await frontend.devices["block"].detach(ass)
            await asyncio.sleep(2)

            # may raise CalledProcessError
            await frontend.run_for_stdio("! ls /dev/xvdi")

            assert device.data.get("test_frontend_domain", None) is None

        with subtests.test(msg="reattach"):
            await frontend.devices["block"].attach(ass)
            await asyncio.sleep(2)

            # may raise CalledProcessError
            await frontend.run_for_stdio("ls /dev/xvdi")
