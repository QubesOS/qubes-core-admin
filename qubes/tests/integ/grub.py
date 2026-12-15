#!/usr/bin/python
# -*- coding: utf-8 -*-
#
# The Qubes OS Project, http://www.qubes-os.org
#
# Copyright (C) 2016 Marek Marczykowski-Górecki
#                                        <marmarek@invisiblethingslab.com>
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
#

"""Tests of qubes booting the kernel of their own disk, with kernel set to "".
The tests use the system qubesd through the Admin API, with the admin_app and
make_vm fixtures of qubesadmin.tests.integ."""

import os
import subprocess
from typing import TYPE_CHECKING

import pytest

import qubes.tests

if TYPE_CHECKING:
    from qubesadmin.tests.integ import AsyncQubes, AsyncVM, MakeVM


def _vm_name(name: str) -> str:
    """Return the name of a test qube, with the test prefix."""
    import qubesadmin.tests.integ

    return qubesadmin.tests.integ.VMPREFIX + name


# installing a kernel and booting three times can take long
@pytest.mark.async_timeout(3600)
class GrubBase:
    virt_mode = None
    kernel = None
    force_dracut = False

    @pytest.fixture(autouse=True)
    def _setup(
        self,
        admin_app: "AsyncQubes",
        make_vm: "MakeVM",
        template: str,
        request: pytest.FixtureRequest,
    ) -> None:
        """Store the app, make_vm and template on the test, and skip unsupported
        templates.

        The dracut tests run only on Debian, since Fedora uses dracut by
        default.
        """
        # pylint: disable=attribute-defined-outside-init
        self.app = admin_app
        self.make_vm = make_vm
        self.template = template
        self.skip_unsupported(template)
        if "dracut" in request.node.name and not template.startswith("debian-"):
            pytest.skip("dracut already tested in default test for Fedora")

    def skip_unsupported(self, template: str) -> None:
        """Skip the test if the template is not supported. Subclasses add their
        own skips."""
        if not template.startswith(("fedora-", "debian-", "archlinux")):
            pytest.skip(
                "Template {} not supported by this test".format(template)
            )

    async def install_packages(self, vm: "AsyncVM") -> None:
        if os.environ.get("QUBES_TEST_SKIP_KERNEL_INSTALL") == "1":
            return
        else:
            print(
                "Installing kernel packages, you can skip by setting "
                "QUBES_TEST_SKIP_KERNEL_INSTALL=1 in environment"
            )
        if self.template.startswith("fedora-"):
            assert (
                not self.force_dracut
            ), "Fedora uses dracut by default already"
            cmd_install1 = (
                "dnf clean expire-cache && "
                "dnf install -y qubes-kernel-vm-support grub2-tools"
            )
            cmd_install2 = "dnf install -y kernel-core"
            cmd_update_grub = "grub2-mkconfig -o /boot/grub2/grub.cfg"
        elif self.template.startswith("debian-"):
            cmd_install1 = (
                "apt-get update && apt-get install -y "
                "qubes-kernel-vm-support grub2-common"
            )
            cmd_install2 = "apt-get install -y linux-image-amd64"
            if self.force_dracut:
                cmd_install1 += " dracut"
                cmd_install2 += " && dracut -f"
            cmd_update_grub = "mkdir -p /boot/grub && update-grub2"
        elif self.template.startswith("archlinux"):
            cmd_install1 = (
                "pacman -S --noconfirm linux grub && grub-install /dev/xvda"
            )
            cmd_install2 = "pacman -S --noconfirm qubes-vm-kernel-support"
            cmd_update_grub = "grub-mkconfig -o /boot/grub/grub.cfg"
        else:
            assert False, "Unsupported template?!"

        # wait for full VM startup first, to have functional network
        await qubes.tests.wait_for_session(vm)

        for cmd in [cmd_install1, cmd_install2, cmd_update_grub]:
            try:
                await vm.run_for_stdio(cmd, user="root")
            except subprocess.CalledProcessError as err:
                pytest.fail(
                    "Failed command: {}\nSTDOUT: {}\nSTDERR: {}".format(
                        cmd, err.stdout, err.stderr
                    )
                )

    async def get_kernel_version(self, vm: "AsyncVM") -> bytes:
        if self.template.startswith("fedora-"):
            cmd_get_kernel_version = (
                "rpm -q kernel-core|sort -V|tail -1|" "cut -d - -f 3-"
            )
        elif self.template.startswith("debian-"):
            cmd_get_kernel_version = (
                "dpkg-query --showformat='${Package}\\n' --show "
                "'linux-image-*-amd64'|sort -V|tail -1|cut -d - -f 3-"
            )
        elif self.template.startswith("archlinux"):
            cmd_get_kernel_version = (
                "pacman -Q linux|sort -V|tail -1|cut -d ' ' -f 2"
                "|sed 's/\\.arch/-arch/'"
            )
        else:
            raise RuntimeError("Unsupported template?!")

        kver, _ = await vm.run_for_stdio(cmd_get_kernel_version, user="root")
        return kver.strip()

    async def assert_xen_scrub_pages_enabled(self, vm: "AsyncVM") -> None:
        """Check that Xen scrub pages is enabled in the qube, or that the qube
        has no such setting.
        """
        stdout, _ = await vm.run_for_stdio(
            "cat /sys/devices/system/xen_memory/xen_memory0/scrub_pages || "
            "echo 1"
        )
        enabled = stdout.decode().strip()
        assert enabled == "1", "Xen scrub pages not enabled in {}".format(
            vm.name
        )

    async def clone_template(self, name: str, cls: str) -> "AsyncVM":
        """Create a copy of the template under test, of the given class, in the
        virt_mode of the test class"""
        vm = await self.app.clone_vm(self.template, _vm_name(name), new_cls=cls)
        vm.label = "red"
        vm.virt_mode = self.virt_mode
        if self.virt_mode == "hvm":
            qubes.tests.SystemTestCase.set_hvm(vm)
        return vm

    async def test_000_standalone_vm(self) -> None:
        testvm1 = await self.clone_template("vm1", "StandaloneVM")
        await testvm1.start()
        await self.install_packages(testvm1)
        kver = await self.get_kernel_version(testvm1)
        await testvm1.shutdown(wait=True)

        testvm1.kernel = self.kernel
        if self.virt_mode == "hvm":
            # HVM has disabled memory-hotplug, which means VM is started with
            # full maxmem and need extra memory for page structures for full
            # maxmem
            testvm1.memory = 450
        await testvm1.start()
        actual_kver, _ = await testvm1.run_for_stdio("uname -r")
        assert actual_kver.strip() == kver

        await self.assert_xen_scrub_pages_enabled(testvm1)

    async def test_001_standalone_vm_dracut(self) -> None:
        self.force_dracut = True
        await self.test_000_standalone_vm()

    async def test_010_template_based_vm(self) -> None:
        test_template = await self.clone_template("template", "TemplateVM")
        testvm1 = await self.make_vm("vm1", template=test_template)
        await test_template.start()
        await self.install_packages(test_template)
        kver = await self.get_kernel_version(test_template)
        await test_template.shutdown(wait=True)

        test_template.kernel = self.kernel
        if self.virt_mode == "hvm":
            # HVM has disabled memory-hotplug, which means VM is started with
            # full maxmem and need extra memory for page structures for full
            # maxmem
            test_template.memory = 450

        # Check if TemplateBasedVM boots and has the right kernel
        await testvm1.start()
        actual_kver, _ = await testvm1.run_for_stdio("uname -r")
        assert actual_kver.strip() == kver

        await self.assert_xen_scrub_pages_enabled(testvm1)

        # And the same for the TemplateVM itself
        await test_template.start()
        actual_kver, _ = await test_template.run_for_stdio("uname -r")
        assert actual_kver.strip() == kver

        await self.assert_xen_scrub_pages_enabled(test_template)

    async def test_011_template_based_vm_dracut(self) -> None:
        self.force_dracut = True
        await self.test_010_template_based_vm()


@pytest.mark.skipif(
    not os.path.exists("/var/lib/qubes/vm-kernels/pvgrub2"),
    reason="grub-xen package not installed",
)
class TC_40_PVGrub(GrubBase):
    __test__ = True
    virt_mode = "pv"
    kernel = None

    def skip_unsupported(self, template: str) -> None:
        """Skip templates whose kernel is compressed with zstd, which pvgrub2
        cannot read, then apply the common skips.
        """
        if "fedora" in template:
            # requires a zstd decompression filter in grub
            # (see grub_file_filter_id enum in grub sources)
            pytest.skip(
                "Fedora kernel is compressed with zstd "
                "which is not supported by pvgrub2"
            )
        if "debian-13" in template:
            # requires a zstd decompression filter in grub
            # (see grub_file_filter_id enum in grub sources)
            pytest.skip(
                "Debian 13 kernel is compressed with zstd "
                "which is not supported by pvgrub2"
            )
        if "archlinux" in template:
            # requires a zstd decompression filter in grub
            # (see grub_file_filter_id enum in grub sources)
            pytest.skip(
                "Archlinux kernel is compressed with zstd "
                "which is not supported by pvgrub2"
            )
        super().skip_unsupported(template)


class TC_41_HVMGrub(GrubBase):
    __test__ = True
    virt_mode = "hvm"
    kernel = None


@pytest.mark.skipif(
    not os.path.exists("/var/lib/qubes/vm-kernels/pvgrub2-pvh"),
    reason="grub2-xen-pvh package not installed",
)
class TC_42_PVHGrub(GrubBase):
    __test__ = True
    virt_mode = "pvh"
    kernel = None
