#
# The Qubes OS Project, https://www.qubes-os.org/
#
# Copyright (C) 2025 Marek Marczykowski-Górecki
#                           <marmarek@invisiblethingslab.com>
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

"""Tests using the system qubesd through the Admin API, with the admin_app and
make_vm fixtures of qubesadmin.tests.integ. TC_06_AnyOS_Misc uses a private
qubesd."""

import asyncio
import os
import shutil
import subprocess
from typing import TYPE_CHECKING

import pytest

import qubes.tests

if TYPE_CHECKING:
    from qubesadmin.tests.integ import AsyncQubes, MakeVM


class TC_06_AnyOS_Misc(qubes.tests.SystemTestCase):
    template = None

    def setUp(self):
        super().setUp()
        self.init_default_template(self.template)

    def _on_event(self, vm, event, *args, **kwargs):
        # pylint: disable=unused-argument
        self.log.info("Received event: %s", event)
        self.fired_events.append(event)

    def _wait_for_event(self, event, timeout):
        self.log.info("Waiting for event '%s'", event)
        for _ in range(timeout):
            if event in self.fired_events:
                break
            self.loop.run_until_complete(asyncio.sleep(1))
        else:
            self.fail(f"didn't receive event '{event}' after {timeout}s")

    def reboot(self, must_start: bool):
        start_time = self.testvm.start_time
        start_events = [
            "domain-pre-start",
            "domain-pre-spawn",
            "domain-spawn",
            "domain-start",
        ]
        events = ["domain-shutdown", *start_events]
        self.fired_events: list[str] = []
        for event in events:
            self.testvm.add_handler(event, self._on_event)
        try:
            self.loop.run_until_complete(
                self.testvm.run_service_for_stdio(
                    "qubes.VMExec+reboot+now", user="root"
                )
            )
        except subprocess.CalledProcessError as e:
            if e.returncode != 129:
                raise
        self._wait_for_event(
            event="domain-shutdown", timeout=self.testvm.shutdown_timeout
        )
        if must_start:
            self._wait_for_event(event=start_events[0], timeout=5)
            for event in start_events[1:]:
                self._wait_for_event(
                    event=event, timeout=self.testvm.qrexec_timeout
                )
            new_start_time = self.testvm.start_time
            self.assertNotEqual(start_time, new_start_time)
        else:
            for _ in range(10):
                if "domain-pre-start" in self.fired_events:
                    self.fail("qube attempted to start again")
                    break
                self.loop.run_until_complete(asyncio.sleep(1))
            self.assertFalse(self.testvm.is_running())
        for event in events:
            self.testvm.remove_handler(event, self._on_event)

    def _reboot_prohibit(self):
        self.gen_testvm()
        self.log.info("Prohibiting reboot and attempting to do it anyway")
        self.loop.run_until_complete(self.testvm.start())
        self.assertTrue(self.testvm.is_running())
        self.testvm.allowed_reboots = 0
        self.reboot(must_start=False)
        self.log.info("Done")

    def _reboot_once(self):
        self.gen_testvm()
        self.log.info("Allows a single reboot but attempt twice")
        self.loop.run_until_complete(self.testvm.start())
        self.assertTrue(self.testvm.is_running())
        self.testvm.allowed_reboots = 1
        self.reboot(must_start=True)
        self.reboot(must_start=False)
        self.log.info("Done")

    def _reboot_infinite(self):
        self.gen_testvm()
        self.log.info("Allows infinite reboots and attempt twice")
        self.loop.run_until_complete(self.testvm.start())
        self.assertTrue(self.testvm.is_running())
        self.testvm.allowed_reboots = -1
        self.reboot(must_start=True)
        self.reboot(must_start=True)
        self.log.info("Done")

    def gen_testvm(self):
        self.testvm = self.app.add_new_vm(
            "AppVM",
            label="red",
            name=self.make_vm_name("vm"),
        )
        self.loop.run_until_complete(self.testvm.create_on_disk())

    def test_015_reboot_prohibit(self):
        self._reboot_prohibit()

    def test_015_reboot_once(self):
        self._reboot_once()

    def test_015_reboot_infinite(self):
        self._reboot_infinite()


class TC_06_AppVM:
    """Tests of AppVMs and other qubes of the template under test."""

    __test__ = True

    def test_010_os_metadata(
        self, admin_app: "AsyncQubes", template: str
    ) -> None:
        """Test that the template reports its distribution and version as
        features.
        """
        tpl = admin_app.domains[template]
        if template.startswith("fedora-"):
            assert tpl.features.get("os-distribution") == "fedora"
            version = template.split("-")[1]
            assert tpl.features.get("os-version") == version
            assert tpl.features.get("os-eol") is not None
        elif template.startswith("debian-"):
            assert tpl.features.get("os-distribution") == "debian"
            version = template.split("-")[1]
            assert tpl.features.get("os-version") == version
            assert tpl.features.get("os-eol") is not None
        elif template.startswith("whonix-"):
            assert tpl.features.get("os-distribution") == "whonix"
            assert tpl.features.get("os-distribution-like") == "debian"
            version = template.split("-")[2]
            assert tpl.features.get("os-version") == version
        elif template.startswith("kali-core"):
            assert tpl.features.get("os-distribution") == "kali"
            assert tpl.features.get("os-distribution-like") == "debian"

    async def test_020_custom_persist(
        self, make_vm: "MakeVM", template: str
    ) -> None:
        """Test that with custom-persist only the listed paths keep their
        changes across a restart.
        """
        testvm = await make_vm("vm", template=template)
        testvm.features["service.custom-persist"] = "1"
        testvm.features["custom-persist.downloads"] = (
            "dir:user:user:0755:/home/user/Downloads"
        )
        testvm.features["custom-persist.local_lib"] = "/usr/local/lib"
        testvm.features["custom-persist.new_dir"] = (
            "dir:user:user:0755:/home/user/new_dir"
        )
        testvm.features["custom-persist.new_file"] = (
            "file:user:user:0644:/home/user/new_file"
        )

        # start first time,
        await testvm.start()
        # do some changes
        try:
            await testvm.run_for_stdio(
                "ls -ld /home/user/Downloads &&"
                "test $(stat -c %U /home/user/Downloads) = user &&"
                "test $(stat -c %G /home/user/Downloads) = user &&"
                "test $(stat -c %a /home/user/Downloads) = 755 &&"
                "echo test1 > /home/user/Downloads/download.txt &&"
                "ls -ld /home/user/new_dir &&"
                "test $(stat -c %U /home/user/new_dir) = user &&"
                "test $(stat -c %G /home/user/new_dir) = user &&"
                "test $(stat -c %a /home/user/new_dir) = 755 &&"
                "echo test2 > /home/user/new_dir/file_in_new_dir.txt &&"
                "mkdir -p /home/user/Documents &&"
                "chown user /home/user/Documents &&"
                "echo test3 > /home/user/Documents/doc.txt &&"
                "echo TEST4=test4 >> /home/user/.bashrc &&"
                "test $(stat -c %U /home/user/new_file) = user &&"
                "test $(stat -c %G /home/user/new_file) = user &&"
                "test $(stat -c %a /home/user/new_file) = 644 &&"
                "echo test5 > /home/user/new_file &&"
                "mkdir -p /usr/local/bin &&"
                "ln -s /bin/true /usr/local/bin/true-copy &&"
                "mkdir -p /usr/local/lib/subdir &&"
                "echo touch /etc/test5.flag >> /rw/config/rc.local &&"
                "echo touch /etc/test6.flag >> /rw/config/rc.local-early &&"
                "chmod +x /rw/config/rc.local-early",
                user="root",
            )
        except subprocess.CalledProcessError as e:
            pytest.fail(
                f"Calling '{e.cmd}' failed with {e.returncode}: "
                f"{e.stdout}{e.stderr}"
            )
        await testvm.shutdown(wait=True)
        # and then start again to compare what survived
        await testvm.start()
        try:
            await testvm.run_for_stdio(
                "grep test1 /home/user/Downloads/download.txt &&"
                "grep test2 /home/user/new_dir/file_in_new_dir.txt &&"
                "! ls -dl /home/user/Documents/doc.txt &&"
                "! grep TEST4=test4 /home/user/.bashrc &&"
                "grep test5 /home/user/new_file &&"
                "! ls -l /usr/local/bin/true-copy &&"
                "ls -dl /usr/local/lib/subdir &&"
                "! ls -dl /etc/test5.flag &&"
                "! ls -dl /etc/test6.flag",
                user="root",
            )
        except subprocess.CalledProcessError as e:
            pytest.fail(
                f"Too much / too little files persisted: {e.stdout}"
                f"{e.stderr}"
            )

    @pytest.mark.skipif(
        not shutil.which("xdotool"), reason="xdotool not installed"
    )
    async def test_121_start_standalone_with_cdrom_vm(
        self, make_vm: "MakeVM", template: str
    ) -> None:
        """Test that qvm-start boots a StandaloneVM from an ISO in another
        qube.
        """
        cdrom_vm = await make_vm("cdrom", template=template)
        await cdrom_vm.start()
        iso_path = await asyncio.to_thread(qubes.tests.create_bootable_iso)
        try:
            with open(iso_path, "rb") as iso_f:
                await cdrom_vm.run_for_stdio(
                    "cat > /home/user/boot.iso", input=iso_f.read()
                )
        finally:
            os.unlink(iso_path)

        # no template: empty disks, the VM can only boot from the ISO
        vm = await make_vm(
            "appvm", cls="StandaloneVM", kernel=None, virt_mode="hvm"
        )

        # start the VM using qvm-start tool, to test --cdrom option there
        p = await asyncio.create_subprocess_exec(
            "qvm-start",
            "--cdrom=" + cdrom_vm.name + ":/home/user/boot.iso",
            vm.name,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        stdout, _ = await p.communicate()
        assert p.returncode == 0, stdout
        # check if VM do not crash instantly
        await asyncio.sleep(50)
        assert vm.is_running()
        # Type 'halt'
        p = await asyncio.create_subprocess_exec(
            "xdotool",
            "search",
            "--name",
            vm.name,
            "type",
            "--window",
            "%1",
            "halt\r",
        )
        assert await p.wait() == 0
        for _ in range(10):
            if not vm.is_running():
                break
            await asyncio.sleep(1)
        assert not vm.is_running()


RELAY_SERVICE = """#!/bin/sh

arg="$1"
target="${arg%%+*}"
target="${target%-remote}"
service="${arg#*+}"

exec qrexec-client-vm \\
    --source-qube="$QREXEC_REMOTE_DOMAIN-remote" -- \\
    "$target" "$service"
"""


class TC_10_RemoteVM:
    """Tests of qrexec calls to RemoteVMs through a relay qube."""

    __test__ = True

    # pylint: disable=unused-argument
    async def test_000_full_connect(
        self, make_vm: "MakeVM", template: str
    ) -> None:
        """vm1 -> relay -> vm2"""
        # like before, the qubes use the default template; *template* only
        # names the class
        # This system plays roles of both local and remove systems each VM is
        # duplicated - once as normal AppVM and then as RemoteVM, and the
        # relay service translates the names
        relay_vm = await make_vm("relay", label="green")
        await relay_vm.start()
        await qubes.tests.create_remote_file(
            relay_vm, "/etc/qubes-rpc/test.Relay", RELAY_SERVICE
        )

        vm1 = await make_vm("vm1")
        await make_vm(
            "vm1-remote",
            cls="RemoteVM",
            relayvm=relay_vm,
            transport_rpc="test.Relay",
        )
        vm2 = await make_vm("vm2")
        await make_vm(
            "vm2-remote",
            cls="RemoteVM",
            relayvm=relay_vm,
            transport_rpc="test.Relay",
        )

        await vm1.start()
        file_content = "this is test"
        await qubes.tests.create_remote_file(
            vm1, "/home/user/test-file.txt", file_content
        )

        # first policy allows the call "locally" and the second allows it
        # "remotely"
        with qubes.tests.qrexec_policy(
            "qubes.Filecopy", vm1.name, vm2.name + "-remote"
        ), qubes.tests.qrexec_policy(
            "qubes.Filecopy", vm1.name + "-remote", vm2.name
        ):
            await vm1.run_for_stdio(
                f"timeout {vm2.qrexec_timeout} qvm-copy-to-vm"
                f" {vm2.name}-remote /home/user/test-file.txt"
            )

        # check if that worked
        received_content, _ = await vm2.run_for_stdio(
            f"cat /home/user/QubesIncoming/{vm1.name}-remote/test-file.txt"
        )
        assert file_content == received_content.decode()
