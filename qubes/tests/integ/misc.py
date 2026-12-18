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
import asyncio
import contextlib
import re
import subprocess
import sys
import unittest
from distutils import spawn

import qubes

import libvirt  # pylint: disable=import-error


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

    def test_020_free_grants_still_mapped(self):
        """Free grants that another qube still maps while the kernel's grant
        reclaim timer runs, without a warning about its accounting"""
        # the race is intermittent, and the timer runs once a second
        seconds = 180
        vm1 = self.app.add_new_vm(
            "AppVM",
            label="red",
            name=self.make_vm_name("vm1"),
            netvm=None,
            vcpus=1,
        )
        vm2 = self.app.add_new_vm(
            "AppVM", label="red", name=self.make_vm_name("vm2"), netvm=None
        )
        self.loop.run_until_complete(
            asyncio.gather(vm1.create_on_disk(), vm2.create_on_disk())
        )
        self.loop.run_until_complete(asyncio.gather(vm1.start(), vm2.start()))
        for vm, check in (
            (vm1, "test -e /dev/xen/gntalloc"),
            (vm1, "test -e /sys/kernel/tracing/events/timer"),
            # kptr_restrict=2 hides the timer function's address from root
            (vm1, "test $(cat /proc/sys/kernel/kptr_restrict) -lt 2"),
            (vm2, "test -e /dev/xen/gntdev"),
        ):
            try:
                self.loop.run_until_complete(
                    vm.run_for_stdio(check, user="root")
                )
            except subprocess.CalledProcessError as e:
                if e.returncode != 1:
                    raise
                self.skipTest(f"'{check}' is false in {vm.name}")
        with open(
            "/usr/share/qubes/tests-data/free-mapped-grants", encoding="utf-8"
        ) as file:
            helper = file.read()
        for vm in (vm1, vm2):
            self.create_remote_file(vm, "/root/free-mapped-grants", helper)

        grant = peer = None
        capped = False
        try:
            grant = self.loop.run_until_complete(
                vm1.run(
                    f"/root/free-mapped-grants grant {vm2.xid} {seconds}",
                    user="root",
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
            )
            line = self.loop.run_until_complete(
                asyncio.wait_for(grant.stdout.readline(), 30)
            )
            refs = line.rstrip(b"\n")
            if not re.fullmatch(rb"[0-9]+(,[0-9]+)*", refs):
                _, stderr = self.loop.run_until_complete(
                    asyncio.wait_for(grant.communicate(), 30)
                )
                self.fail(f"no grant references from {vm1.name}: {stderr}")
            # With its CPU capped, Xen can deschedule vm1 inside
            # gnttab_add_deferred(), between adding a grant to the deferred
            # list and counting it, while the reclaim timer expires.
            vm1.libvirt_domain.setSchedulerParameters({"cap": 5})
            capped = True
            peer = self.loop.run_until_complete(
                vm2.run(
                    f"/root/free-mapped-grants map {vm1.xid} {refs.decode()}",
                    user="root",
                    stderr=subprocess.PIPE,
                )
            )
            (stdout, stderr), (_, peer_stderr) = self.loop.run_until_complete(
                asyncio.wait_for(
                    asyncio.gather(grant.communicate(), peer.communicate()),
                    seconds + 60,
                )
            )
        finally:
            for proc in (grant, peer):
                if proc:
                    with contextlib.suppress(ProcessLookupError):
                        proc.kill()
                    self.loop.run_until_complete(proc.wait())
            if capped:
                try:
                    vm1.libvirt_domain.setSchedulerParameters({"cap": 0})
                except libvirt.libvirtError as e:
                    # vm1 may have stopped, for example on a kernel panic
                    self.log.warning("Failed to remove the CPU cap: %s", e)
        self.assertEqual(
            (grant.returncode, peer.returncode),
            (0, 0),
            f"{vm1.name}: {stderr} {vm2.name}: {peer_stderr}",
        )
        cycles, overlaps = map(int, stdout.split())
        self.log.info("%d cycles, timer ran during %d frees", cycles, overlaps)
        self.assertGreater(overlaps, 0, "the timer never ran during a free")
        dmesg, _ = self.loop.run_until_complete(
            vm1.run_for_stdio("dmesg", user="root")
        )
        self.assertEqual(
            [
                line
                for line in dmesg.decode().splitlines()
                if "WARNING" in line and "gnttab_handle_deferred" in line
            ],
            [],
        )


class TC_06_AppVMMixin(object):
    template = None

    def setUp(self):
        super(TC_06_AppVMMixin, self).setUp()
        self.init_default_template(self.template)

    def test_010_os_metadata(self):
        tpl = self.app.default_template
        if self.template.startswith("fedora-"):
            self.assertEqual(tpl.features.get("os-distribution"), "fedora")
            version = self.template.split("-")[1]
            self.assertEqual(tpl.features.get("os-version"), version)
            self.assertIsNotNone(tpl.features.get("os-eol"))
        elif self.template.startswith("debian-"):
            self.assertEqual(tpl.features.get("os-distribution"), "debian")
            version = self.template.split("-")[1]
            self.assertEqual(tpl.features.get("os-version"), version)
            self.assertIsNotNone(tpl.features.get("os-eol"))
        elif self.template.startswith("whonix-"):
            self.assertEqual(tpl.features.get("os-distribution"), "whonix")
            self.assertEqual(tpl.features.get("os-distribution-like"), "debian")
            version = self.template.split("-")[2]
            self.assertEqual(tpl.features.get("os-version"), version)
        elif self.template.startswith("kali-core"):
            self.assertEqual(tpl.features.get("os-distribution"), "kali")
            self.assertEqual(tpl.features.get("os-distribution-like"), "debian")

    def test_020_custom_persist(self):
        self.testvm = self.app.add_new_vm(
            "AppVM",
            label="red",
            name=self.make_vm_name("vm"),
        )
        self.loop.run_until_complete(self.testvm.create_on_disk())
        self.testvm.features["service.custom-persist"] = "1"
        self.testvm.features["custom-persist.downloads"] = (
            "dir:user:user:0755:/home/user/Downloads"
        )
        self.testvm.features["custom-persist.local_lib"] = "/usr/local/lib"
        self.testvm.features["custom-persist.new_dir"] = (
            "dir:user:user:0755:/home/user/new_dir"
        )
        self.testvm.features["custom-persist.new_file"] = (
            "file:user:user:0644:/home/user/new_file"
        )
        self.app.save()

        # start first time,
        self.loop.run_until_complete(self.testvm.start())
        # do some changes
        try:
            self.loop.run_until_complete(
                self.testvm.run_for_stdio(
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
            )
        except subprocess.CalledProcessError as e:
            self.fail(
                f"Calling '{e.cmd}' failed with {e.returncode}: "
                f"{e.stdout}{e.stderr}"
            )
        self.loop.run_until_complete(self.testvm.shutdown(wait=True))
        # and then start again to compare what survived
        self.loop.run_until_complete(self.testvm.start())
        try:
            self.loop.run_until_complete(
                self.testvm.run_for_stdio(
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
            )
        except subprocess.CalledProcessError as e:
            self.fail(
                f"Too much / too little files persisted: {e.stdout}"
                f"{e.stderr}"
            )

    @unittest.skipUnless(
        spawn.find_executable("xdotool"), "xdotool not installed"
    )
    def test_121_start_standalone_with_cdrom_vm(self):
        cdrom_vmname = self.make_vm_name("cdrom")
        self.cdrom_vm = self.app.add_new_vm(
            "AppVM", label="red", name=cdrom_vmname
        )
        self.loop.run_until_complete(self.cdrom_vm.create_on_disk())
        self.loop.run_until_complete(self.cdrom_vm.start())
        iso_path = self.create_bootable_iso()
        with open(iso_path, "rb") as iso_f:
            self.loop.run_until_complete(
                self.cdrom_vm.run_for_stdio(
                    "cat > /home/user/boot.iso", stdin=iso_f
                )
            )

        vmname = self.make_vm_name("appvm")
        self.vm = self.app.add_new_vm("StandaloneVM", label="red", name=vmname)
        self.loop.run_until_complete(self.vm.create_on_disk())
        self.vm.kernel = None
        self.vm.virt_mode = "hvm"

        # start the VM using qvm-start tool, to test --cdrom option there
        p = self.loop.run_until_complete(
            asyncio.create_subprocess_exec(
                "qvm-start",
                "--cdrom=" + cdrom_vmname + ":/home/user/boot.iso",
                self.vm.name,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
        )
        stdout, _ = self.loop.run_until_complete(p.communicate())
        self.assertEqual(p.returncode, 0, stdout)
        # check if VM do not crash instantly
        self.loop.run_until_complete(asyncio.sleep(50))
        self.assertTrue(self.vm.is_running())
        # Type 'halt'
        subprocess.check_call(
            [
                "xdotool",
                "search",
                "--name",
                self.vm.name,
                "type",
                "--window",
                "%1",
                "halt\r",
            ]
        )
        for _ in range(10):
            if not self.vm.is_running():
                break
            self.loop.run_until_complete(asyncio.sleep(1))
        self.assertFalse(self.vm.is_running())


class TC_10_RemoteVMMixin:
    def setUp(self):
        super().setUp()
        relay_name = self.make_vm_name("relay")
        self.relay_vm = self.app.add_new_vm(
            "AppVM", label="green", name=relay_name
        )
        self.loop.run_until_complete(self.relay_vm.create_on_disk())
        self.loop.run_until_complete(self.relay_vm.start())

        self.create_remote_file(
            self.relay_vm,
            "/etc/qubes-rpc/test.Relay",
            """#!/bin/sh

arg="$1"
target="${arg%%+*}"
target="${target%-remote}"
service="${arg#*+}"

exec qrexec-client-vm \\
    --source-qube="$QREXEC_REMOTE_DOMAIN-remote" -- \\
    "$target" "$service"
""",
        )

    def test_000_full_connect(self):
        """vm1 -> relay -> vm2"""
        # This system plays roles of both local and remove systems each VM is
        # duplicated - once as normal AppVM and then as RemoteVM, and the
        # relay service translates the names

        vm1_name = self.make_vm_name("vm1")
        self.vm1 = self.app.add_new_vm("AppVM", label="red", name=vm1_name)
        self.loop.run_until_complete(self.vm1.create_on_disk())
        self.vm1_remote = self.app.add_new_vm(
            "RemoteVM",
            label="red",
            name=vm1_name + "-remote",
            relayvm=self.relay_vm,
        )
        self.vm1_remote.transport_rpc = "test.Relay"

        vm2_name = self.make_vm_name("vm2")
        self.vm2 = self.app.add_new_vm("AppVM", label="red", name=vm2_name)
        self.loop.run_until_complete(self.vm2.create_on_disk())
        self.vm2_remote = self.app.add_new_vm(
            "RemoteVM",
            label="red",
            name=vm2_name + "-remote",
            relayvm=self.relay_vm,
        )
        self.vm2_remote.transport_rpc = "test.Relay"

        self.loop.run_until_complete(self.vm1.start())
        file_content = "this is test"
        self.create_remote_file(
            self.vm1, "/home/user/test-file.txt", file_content
        )

        # first policy allows the call "locally" and the second allows it
        # "remotely"
        with self.qrexec_policy(
            "qubes.Filecopy", vm1_name, vm2_name + "-remote"
        ), self.qrexec_policy("qubes.Filecopy", vm1_name + "-remote", vm2_name):
            self.loop.run_until_complete(
                self.vm1.run_for_stdio(
                    f"timeout {self.vm2.qrexec_timeout} qvm-copy-to-vm"
                    f" {vm2_name}-remote /home/user/test-file.txt"
                )
            )

        # check if that worked
        received_content, _ = self.loop.run_until_complete(
            self.vm2.run_for_stdio(
                f"cat /home/user/QubesIncoming/{vm1_name}-remote/test-file.txt"
            )
        )
        self.assertEqual(file_content, received_content.decode())


def create_testcases_for_templates():
    yield from qubes.tests.create_testcases_for_templates(
        "TC_06_AppVM",
        TC_06_AppVMMixin,
        qubes.tests.SystemTestCase,
        module=sys.modules[__name__],
    )
    yield from qubes.tests.create_testcases_for_templates(
        "TC_10_RemoteVM",
        TC_10_RemoteVMMixin,
        qubes.tests.SystemTestCase,
        module=sys.modules[__name__],
    )


def load_tests(loader, tests, pattern):
    tests.addTests(loader.loadTestsFromNames(create_testcases_for_templates()))

    return tests


qubes.tests.maybe_create_testcases_on_import(create_testcases_for_templates)

# vim: ts=4 sw=4 et
