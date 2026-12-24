# pylint: disable=invalid-name

#
# The Qubes OS Project, https://www.qubes-os.org/
#
# Copyright (C) 2014-2015
#                   Marek Marczykowski-Górecki <marmarek@invisiblethingslab.com>
# Copyright (C) 2015  Wojtek Porczyk <woju@invisiblethingslab.com>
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

from distutils import spawn

import asyncio
import contextlib
import json
import os
import subprocess
import tempfile
import time
import unittest

import shutil

import sys

import qubes
import qubes.exc
import qubes.firewall
import qubes.tests
import qubes.storage
import qubes.vm.appvm
import qubes.vm.qubesvm
import qubes.vm.standalonevm
import qubes.vm.templatevm

import libvirt  # pylint: disable=import-error


async def defer_tpl(
    test_case, qube: qubes.vm.appvm.AppVM | qubes.vm.dispvm.DispVM
) -> None:
    template = qube.template
    if qube.klass == "AppVM":
        template_alt = test_case.app.add_new_vm(
            qubes.vm.templatevm.TemplateVM,
            name=test_case.make_vm_name("defer-tpl-alt"),
            label="red",
        )
    elif qube.klass == "DispVM":
        template_alt = test_case.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name=test_case.make_vm_name("defer-tpl-alt"),
            label="red",
            template_for_dispvms=True,
        )
    else:
        raise TypeError("Received invalid qube class")
    template_alt.clone_properties(template)
    template_alt.features.update(template.features)
    template_alt.tags.update(template.tags)
    await template_alt.clone_disk_files(template)
    template.features["template-name"] = template.name
    template_alt.features["template-name"] = template_alt.name

    dispvms: set[qubes.vm.dispvm.DispVM] = ()
    if getattr(qube, "template_for_dispvms", False):
        dispvms = test_case.app.domains.get_vms_based_on(qube)

    def get_tpl_vol_vid(qube):
        if qube.klass == "DispVM":
            volume = "private"
        else:
            volume = "root"
        vid = qube.volumes[volume].source.vid
        return vid

    def get_tpl_vol_path(qube):
        if getattr(qube, "template_for_dispvms", False):
            volume = "private"
        else:
            volume = "root"
        vid = qube.volumes[volume].vid
        return vid

    def check_root_source(qube, template):
        test_case.assertEqual(
            qube.volumes["root"].source.vid, template.volumes["root"].vid
        )

    def check_deferred(qube, active, deferred):
        test_case.assertEqual(qube.template, deferred)
        test_case.assertEqual(qube.active_template, active)
        test_case.assertEqual(get_tpl_vol_vid(qube), get_tpl_vol_path(active))
        test_case.assertEqual(
            qube.features.check_with_template("template-name"), active.name
        )
        test_case.assertEqual(
            qube.features.check_with_template("template-name", active=False),
            deferred.name,
        )
        test_case.assertEqual(
            qube.features.check_with_template_and_adminvm("template-name"),
            active.name,
        )
        test_case.assertEqual(
            qube.features.check_with_template_and_adminvm(
                "template-name", active=False
            ),
            deferred.name,
        )
        test_case.assertTrue(
            qube in qube.app.domains.get_vms_based_on(qube.active_template)
        )
        if active != deferred:
            test_case.assertTrue(
                qube not in qube.app.domains.get_vms_based_on(qube.template)
            )
            test_case.assertFalse(qube.property_is_default("active_template"))
        else:
            test_case.assertTrue(qube.property_is_default("active_template"))

    test_case.log.warning("Testing prop is sane")
    check_deferred(qube, active=template, deferred=template)
    for dispvm in dispvms:
        check_root_source(dispvm, template)

    test_case.log.warning("Testing changing template when halted")
    qube.template = template_alt
    check_deferred(qube, active=template_alt, deferred=template_alt)
    for dispvm in dispvms:
        if dispvm.is_halted():
            check_root_source(dispvm, template_alt)
        else:
            check_root_source(dispvm, template)

    test_case.log.warning("Test changing template when running is deferred")
    for dispvm in dispvms:
        if dispvm.is_halted():
            check_root_source(dispvm, template_alt)
            continue
        check_root_source(dispvm, template)
        await dispvm.kill()
        await test_case.start_vm(dispvm)
        check_root_source(dispvm, template_alt)
    await test_case.start_vm(qube)
    qube.template = template
    check_deferred(qube, active=template_alt, deferred=template)
    for dispvm in dispvms:
        check_root_source(dispvm, template_alt)

    test_case.log.warning("Test deferred template is applied on shutdown")
    await qube.shutdown(wait=True)
    check_deferred(qube, active=template, deferred=template)
    for dispvm in dispvms:
        if dispvm.is_halted():
            check_root_source(dispvm, template)
        else:
            check_root_source(dispvm, template_alt)
            await dispvm.kill()
            check_root_source(dispvm, template)

    test_case.log.warning(
        "Test template changes allows the qube to have a session"
    )
    await test_case.start_vm(qube)
    await qube.kill()
    for dispvm in dispvms:
        await test_case.start_vm(dispvm)
        await dispvm.kill()


class TC_00_Basic(qubes.tests.SystemTestCase):
    def setUp(self):
        super(TC_00_Basic, self).setUp()
        self.init_default_template()

    def test_000_qubes_create(self):
        self.assertIsInstance(self.app, qubes.Qubes)

    def test_100_qvm_create(self):
        vmname = self.make_vm_name("appvm")

        vm = self.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name=vmname,
            template=self.app.default_template,
            label="red",
        )

        self.assertIsNotNone(vm)
        self.assertEqual(vm.name, vmname)
        self.assertEqual(vm.template, self.app.default_template)
        self.loop.run_until_complete(vm.create_on_disk())

        with self.assertNotRaises(qubes.exc.QubesException):
            self.loop.run_until_complete(vm.storage.verify())

    def test_040_qdb_watch(self):
        flag = set()

        def handler(vm, event, path):
            if path == "/test-watch-path":
                flag.add(True)

        vm = self.app.domains[0]
        vm.watch_qdb_path("/test-watch-path")
        vm.add_handler("domain-qdb-change:/test-watch-path", handler)
        self.assertFalse(flag)
        vm.untrusted_qdb.write("/test-watch-path", "test-value")
        self.loop.run_until_complete(asyncio.sleep(0.1))
        self.assertTrue(flag)

    @unittest.skipUnless(
        spawn.find_executable("xdotool"), "xdotool not installed"
    )
    def test_120_start_standalone_with_cdrom_dom0(self):
        vmname = self.make_vm_name("appvm")
        self.vm = self.app.add_new_vm("StandaloneVM", label="red", name=vmname)
        self.loop.run_until_complete(self.vm.create_on_disk())
        self.vm.kernel = None
        self.vm.virt_mode = "hvm"

        iso_path = self.create_bootable_iso()
        # start the VM using qvm-start tool, to test --cdrom option there
        p = self.loop.run_until_complete(
            asyncio.create_subprocess_exec(
                "qvm-start",
                "--cdrom=dom0:" + iso_path,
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

    def test_121_start_uefi(self):
        vmname = self.make_vm_name("appvm")
        self.vm = self.app.add_new_vm("StandaloneVM", label="red", name=vmname)
        self.loop.run_until_complete(self.vm.create_on_disk())
        self.vm.kernel = None
        self.vm.virt_mode = "hvm"
        self.vm.features["uefi"] = "1"
        iso_path = self.create_bootable_iso()
        # start the VM using qvm-start tool, to test --cdrom option there
        p = self.loop.run_until_complete(
            asyncio.create_subprocess_exec(
                "qvm-start",
                "--cdrom=dom0:" + iso_path,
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

    def test_130_autostart_disable_on_remove(self):
        vm = self.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name=self.make_vm_name("vm"),
            template=self.app.default_template,
            label="red",
        )

        self.assertIsNotNone(vm)
        self.loop.run_until_complete(vm.create_on_disk())
        vm.autostart = True
        self.assertTrue(
            os.path.exists(
                "/etc/systemd/system/multi-user.target.wants/"
                "qubes-vm@{}.service".format(vm.name)
            ),
            "systemd service not enabled by autostart=True",
        )
        del self.app.domains[vm]
        self.loop.run_until_complete(vm.remove_from_disk())
        self.assertFalse(
            os.path.exists(
                "/etc/systemd/system/multi-user.target.wants/"
                "qubes-vm@{}.service".format(vm.name)
            ),
            "systemd service not disabled on domain remove",
        )

    async def _test_195_on_domain_shutdown(self, vm, event, **_kwargs):
        """Simulate domain-shutdown"""
        # pylint: disable=unused-argument
        self.log.warning("domain-shutdown called, schedule another shutdown")
        self.shutdown_event_called += 1
        self.assertTrue(self.vm.is_halted())
        self.assertFalse(self.vm.is_running())
        self.shutdown_wait_task = asyncio.create_task(
            self.vm.shutdown(wait=True)
        )

    async def _test_195_on_domain_stopped(self, vm, event, **_kwargs):
        """Simulate slow domain-stopped"""
        # pylint: disable=unused-argument
        self.log.warning("domain-stopped called, sleep a bit")
        await asyncio.sleep(5)

    def test_195_shutdown_concurrent(self):
        """
        Domain shutdown made twice.
        """
        # pylint: disable=attribute-defined-outside-init
        self.shutdown_wait_task = None
        vmname = self.make_vm_name("appvm")
        self.shutdown_event_called = 0

        self.vm = self.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name=vmname,
            template=self.app.default_template,
            label="red",
        )
        self.loop.run_until_complete(self.vm.create_on_disk())
        self.loop.run_until_complete(self.vm.start())
        self.vm.add_handler(
            "domain-shutdown", self._test_195_on_domain_shutdown
        )
        self.vm.add_handler("domain-stopped", self._test_195_on_domain_stopped)
        self.loop.run_until_complete(self.vm.shutdown())
        for _ in range(10):
            if self.shutdown_wait_task:
                break
            self.loop.run_until_complete(asyncio.sleep(1))
        else:
            self.fail("shutdown task not scheduled")
        with self.assertNotRaises(qubes.exc.QubesVMNotStartedError):
            self.loop.run_until_complete(self.shutdown_wait_task)
        self.assertTrue(self.shutdown_wait_task.done())
        self.assertIsNone(self.shutdown_wait_task.exception())
        self.shutdown_wait_task = None
        self.assertEqual(self.shutdown_event_called, 1)
        self.vm.remove_handler(
            "domain-shutdown", self._test_195_on_domain_shutdown
        )
        self.vm.add_handler("domain-stopped", self._test_195_on_domain_stopped)

    async def _test_196_on_domain_shutdown(self, vm, event, **_kwargs):
        """Simulate failure on domain-shutdown"""
        self.log.warning("domain-shutdown called, let's fail")
        self.assertEqual(vm.get_power_state(), "Halted")
        raise ValueError()

    def test_196_shutdown_event_failed_stop(self):
        """Regression test for 11278 - pure events edition

        Domain shutdown made, but domain-shutdown fails.
        """
        vmname = self.make_vm_name("appvm")

        self.vm = self.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name=vmname,
            template=self.app.default_template,
            label="red",
        )
        self.loop.run_until_complete(self.vm.create_on_disk())
        self.loop.run_until_complete(self.vm.start())
        self.vm.add_handler(
            "domain-shutdown", self._test_196_on_domain_shutdown
        )

        with self.assertRaises(ValueError):
            self.loop.run_until_complete(self.vm.shutdown(wait=True))
        self.vm.remove_handler(
            "domain-shutdown", self._test_196_on_domain_shutdown
        )
        self.assertTrue(self.vm.is_halted())
        self.assertFalse(self.vm.is_running())

    def test_197_shutdown_event_timeout(self):
        """Regression test for 11278 - pure events edition

        Domain shutdown times out.
        """
        vmname = self.make_vm_name("appvm")

        self.vm = self.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name=vmname,
            template=self.app.default_template,
            label="red",
        )
        self.loop.run_until_complete(self.vm.create_on_disk())
        self.loop.run_until_complete(self.vm.start())
        proc = self.loop.run_until_complete(
            self.vm.run("echo freeze >/sys/power/state", user="root")
        )
        self.loop.run_until_complete(asyncio.sleep(2))
        try:
            with self.assertRaises(qubes.exc.QubesVMShutdownTimeoutError):
                self.loop.run_until_complete(self.vm.shutdown(wait=True))
            self.assertFalse(self.vm.is_halted())
            self.assertTrue(self.vm.is_running())
            self.loop.run_until_complete(self.vm.kill())
            self.assertTrue(self.vm.is_halted())
            self.assertFalse(self.vm.is_running())
        finally:
            try:
                proc.kill()
                self.loop.run_until_complete(proc.wait())
            except ProcessLookupError:
                pass

    async def _test_198_on_domain_pre_shutdown(self, vm, event, **_kwargs):
        """Simulate failure in domain-pre-shutdown"""
        self.log.warning(
            "domain-pre-shutdown called, let's abruptly destroy the domain"
        )
        vm.libvirt_domain.destroy()

    def test_198_shutdown_event_pre_shutdown_race(self):
        """Regression test for 11278 - pure events edition

        domain-pre-shutdown destroys the domain, system should still behave
        well.
        """
        vmname = self.make_vm_name("appvm")

        self.vm = self.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name=vmname,
            template=self.app.default_template,
            label="red",
        )
        self.loop.run_until_complete(self.vm.create_on_disk())
        self.loop.run_until_complete(self.vm.start())
        self.vm.add_handler(
            "domain-pre-shutdown", self._test_198_on_domain_pre_shutdown
        )

        self.loop.run_until_complete(self.vm.shutdown())
        self.vm.remove_handler(
            "domain-pre-shutdown", self._test_198_on_domain_pre_shutdown
        )
        self.assertTrue(self.vm.is_halted())
        self.assertFalse(self.vm.is_running())

    async def _test_199_on_domain_shutdown(self, vm, event, **_kwargs):
        """Simulate slow domain-shutdown"""
        self.log.warning(
            "domain-shutdown called, let's sleep beyond shutdown_timeout"
        )
        await asyncio.sleep(vm.shutdown_timeout + 5)

    def test_199_shutdown_event_timeout_race(self):
        """Regression test for 11278 - pure events edition

        Domain shutdown is acknowledged, but domain-stopped can take too long
        depending on the volumes, that would timeout the shutdown. We test with
        domain-shutdown instead of domain-stopped to not prevent volume removal.
        """
        vmname = self.make_vm_name("appvm")

        self.vm = self.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name=vmname,
            template=self.app.default_template,
            label="red",
        )
        self.loop.run_until_complete(self.vm.create_on_disk())
        self.loop.run_until_complete(self.vm.start())
        self.vm.add_handler(
            "domain-shutdown", self._test_199_on_domain_shutdown
        )

        # Use "kill" to speed up domain destruction on the hypervisor level.
        # All remaining tasks are event handling. Reduce the timeout to not
        # make the test take too long.
        self.vm.shutdown_timeout = 20
        self.loop.run_until_complete(self.vm.shutdown(wait=True))
        self.vm.remove_handler(
            "domain-shutdown", self._test_199_on_domain_shutdown
        )
        self.assertTrue(self.vm.is_halted())
        self.assertFalse(self.vm.is_running())

    def _test_200_on_domain_start(self, vm, event, **_kwargs):
        """Simulate domain crash just after startup"""
        vm.libvirt_domain.destroy()

    def test_200_shutdown_event_race(self):
        """Regression test for 3164"""
        vmname = self.make_vm_name("appvm")

        self.vm = self.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name=vmname,
            template=self.app.default_template,
            label="red",
        )
        # help the luck a little - don't wait for qrexec to easier win the race
        self.vm.features["qrexec"] = False
        self.loop.run_until_complete(self.vm.create_on_disk())
        # another way to help the luck a little - make sure the private
        # volume is first in dict - this way if any volume action fails,
        # it will be at or after private volume - not before (preventing
        # private volume action)
        old_volumes = self.vm.volumes
        self.vm.volumes = {"private": old_volumes.pop("private")}
        self.vm.volumes.update(old_volumes.items())
        del old_volumes

        self.loop.run_until_complete(self.vm.start())

        # kill it the way it does not give a chance for domain-shutdown it
        # execute
        self.vm.libvirt_domain.destroy()

        # now, lets try to start the VM again, before domain-shutdown event
        # got handled (#3164), and immediately trigger second domain-shutdown
        self.vm.add_handler("domain-start", self._test_200_on_domain_start)
        try:
            self.loop.run_until_complete(self.vm.start())
        except asyncio.CancelledError:
            pass

        # and give a chance for both domain-shutdown handlers to execute
        self.loop.run_until_complete(asyncio.sleep(1))
        with self.assertNotRaises(qubes.exc.QubesException):
            # if the above caused two domain-shutdown handlers being called
            # one after another, private volume is gone
            self.loop.run_until_complete(self.vm.storage.verify())

    def _test_201_on_domain_pre_start(self, vm, event, **_kwargs):
        """Simulate domain crash just after startup"""
        if not self.domain_shutdown_handled and not self.test_failure_reason:
            self.test_failure_reason = (
                "domain-shutdown event was not dispatched before subsequent "
                "start"
            )
        self.domain_shutdown_handled = False

    def _test_201_domain_shutdown_handler(self, vm, event, **kwargs):
        if self.domain_shutdown_handled and not self.test_failure_reason:
            self.test_failure_reason = "domain-shutdown event received twice"
        self.domain_shutdown_handled = True

    def test_201_shutdown_event_race(self):
        """Regression test for 3164 - pure events edition"""
        vmname = self.make_vm_name("appvm")

        self.vm = self.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name=vmname,
            template=self.app.default_template,
            label="red",
        )
        # help the luck a little - don't wait for qrexec to easier win the race
        self.vm.features["qrexec"] = False
        self.loop.run_until_complete(self.vm.create_on_disk())

        # do not throw exception from inside event handler - test framework
        # will not recover from it (various objects leaks)
        self.test_failure_reason = None
        self.domain_shutdown_handled = False
        self.vm.add_handler(
            "domain-shutdown", self._test_201_domain_shutdown_handler
        )

        self.loop.run_until_complete(self.vm.start())

        if self.test_failure_reason:
            self.fail(self.test_failure_reason)

        self.vm.add_handler(
            "domain-pre-start", self._test_201_on_domain_pre_start
        )

        # kill it the way it does not give a chance for domain-shutdown it
        # execute
        self.vm.libvirt_domain.destroy()

        # now, lets try to start the VM again, before domain-shutdown event
        # got handled (#3164), and immediately trigger second domain-shutdown
        self.vm.add_handler("domain-start", self._test_200_on_domain_start)
        try:
            self.loop.run_until_complete(self.vm.start())
        except asyncio.CancelledError:
            pass

        if self.test_failure_reason:
            self.fail(self.test_failure_reason)

        while self.vm.get_power_state() != "Halted":
            self.loop.run_until_complete(asyncio.sleep(1))
        # and give a chance for both domain-shutdown handlers to execute
        self.loop.run_until_complete(asyncio.sleep(3))
        # wait for running shutdown handler to complete
        self.loop.run_until_complete(self.vm._domain_stopped_lock.acquire())
        self.vm._domain_stopped_lock.release()

        if self.test_failure_reason:
            self.fail(self.test_failure_reason)

        self.assertTrue(
            self.domain_shutdown_handled,
            "second domain-shutdown event was not dispatched after domain "
            "shutdown",
        )

    def _check_udev_for_uuid(self, uuid_value):
        udev_data_path = "/run/udev/data"
        for udev_item in os.listdir(udev_data_path):
            # check only block devices
            if not udev_item.startswith("b"):
                continue
            with open(os.path.join(udev_data_path, udev_item)) as udev_file:
                self.assertNotIn(
                    uuid_value,
                    udev_file.read(),
                    "udev parsed filesystem UUID! " + udev_item,
                )

    def assertVolumesExcludedFromUdev(self, vm):
        try:
            # first boot, mkfs private volume
            self.loop.run_until_complete(vm.start())
            self.loop.run_until_complete(self.wait_for_session(vm))
            # get private volume UUID
            private_uuid, _ = self.loop.run_until_complete(
                vm.run_for_stdio("blkid -o value /dev/xvdb", user="root")
            )
            private_uuid = private_uuid.decode().splitlines()[0]

            # now check if dom0 udev know about it - it shouldn't
            self._check_udev_for_uuid(private_uuid)

            # now restart the VM and check again
            self.loop.run_until_complete(vm.shutdown(wait=True))
            self.loop.run_until_complete(vm.start())

            self._check_udev_for_uuid(private_uuid)
        finally:
            del vm

    def _test_140_on_domain_paused(self, vm, event, **kwargs):
        self.domain_paused_received = True

    def test_140_libvirt_events_reconnect(self):
        vmname = self.make_vm_name("vm")

        self.vm = self.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name=vmname,
            template=self.app.default_template,
            label="red",
        )
        self.loop.run_until_complete(self.vm.create_on_disk())
        self.loop.run_until_complete(self.vm.start())
        p = self.loop.run_until_complete(
            asyncio.create_subprocess_exec("systemctl", "restart", "virtxend")
        )
        self.loop.run_until_complete(p.communicate())
        # check if events still works
        self.domain_paused_received = False
        self.vm.add_handler("domain-paused", self._test_140_on_domain_paused)
        self.loop.run_until_complete(self.vm.pause())
        self.loop.run_until_complete(self.vm.kill())
        self.loop.run_until_complete(asyncio.sleep(1))
        self.assertTrue(
            self.domain_paused_received,
            "event not received after libvirt restart",
        )

    def test_141_libvirt_objects_reconnect(self):
        vmname = self.make_vm_name("vm")

        # make sure libvirt object is cached
        self.app.domains[0].libvirt_domain.isActive()
        p = self.loop.run_until_complete(
            asyncio.create_subprocess_exec("systemctl", "restart", "virtxend")
        )
        self.loop.run_until_complete(p.communicate())
        # trigger reconnect
        with self.assertNotRaises(libvirt.libvirtError):
            self.app.vmm.libvirt_conn.getHostname()

        # check if vm object still works
        with self.assertNotRaises(libvirt.libvirtError):
            self.app.domains[0].libvirt_domain.isActive()

    def _test_142_on_domain_resumed(self, vm, event, **kwargs):
        self.domain_resumed_received = True

    def _test_142_on_domain_suspended(self, vm, event, **kwargs):
        self.domain_suspended_received = True

    def _test_142_on_domain_paused(self, vm, event, **kwargs):
        self.domain_paused_received = True

    def _test_142_on_domain_unpaused(self, vm, event, **kwargs):
        self.domain_unpaused_received = True

    def _test_142_on_domain_shutdown(self, vm, event, **kwargs):
        self.domain_shutdown_received = True

    async def async_subprocess(self, *args):
        p = await asyncio.create_subprocess_exec(*args)
        await p.communicate()

    @contextlib.asynccontextmanager
    async def _without_virtxend(self):
        self.log.info("stopping virtxend")
        await self.async_subprocess(
            "systemctl", "mask", "--runtime", "virtxend"
        )
        await self.async_subprocess("systemctl", "stop", "virtxend")
        try:
            yield
        finally:
            self.log.info("starting virtxend")
            await self.async_subprocess(
                "systemctl", "unmask", "--runtime", "virtxend"
            )
            await self.async_subprocess("systemctl", "start", "virtxend")

    async def _test_142_libvirt_reconnect_invalidate_cache(self):
        await self.vm.create_on_disk()
        await self.vm.start()
        await self.vm.run_service_for_stdio("qubes.WaitForRunningSystem")
        await self.vm.run_service_for_stdio("qubes.WaitForSession")

        self.log.info("test suspend")
        async with self._without_virtxend():
            self.domain_suspended_received = False
            self.vm.add_handler(
                "domain-suspended", self._test_142_on_domain_suspended
            )
            await self.async_subprocess(
                "xl",
                "suspend",
                self.vm.name,
            )
        self.assertTrue(self.vm.is_suspended())
        await asyncio.sleep(3)
        self.assertTrue(
            self.domain_suspended_received,
            "event not received after libvirt reconnection",
        )

        self.log.info("test resume")
        async with self._without_virtxend():
            self.domain_resumed_received = False
            self.vm.add_handler(
                "domain-resumed", self._test_142_on_domain_resumed
            )
            await self.async_subprocess("xl", "resume", self.vm.name)
        self.assertTrue(self.vm.is_running())
        self.assertEqual(self.vm.get_power_state(), "Running")
        await asyncio.sleep(3)
        self.assertTrue(
            self.domain_resumed_received,
            "event not received after libvirt reconnection",
        )

        self.log.info("test pause")
        async with self._without_virtxend():
            self.domain_paused_received = False
            self.vm.add_handler(
                "domain-paused", self._test_142_on_domain_paused
            )
            await self.async_subprocess("xl", "pause", self.vm.name)
        self.assertTrue(self.vm.is_paused())
        await asyncio.sleep(3)
        self.assertTrue(
            self.domain_paused_received,
            "event not received after libvirt reconnection",
        )

        self.log.info("test unpause")
        async with self._without_virtxend():
            self.domain_unpaused_received = False
            self.vm.add_handler(
                "domain-unpaused", self._test_142_on_domain_unpaused
            )
            await self.async_subprocess("xl", "unpause", self.vm.name)
        self.assertTrue(self.vm.is_running())
        self.assertEqual(self.vm.get_power_state(), "Running")
        await asyncio.sleep(3)
        self.assertTrue(
            self.domain_unpaused_received,
            "event not received after libvirt reconnection",
        )

        self.log.info("test shutdown")
        async with self._without_virtxend():
            self.domain_shutdown_received = False
            self.vm.add_handler(
                "domain-shutdown", self._test_142_on_domain_shutdown
            )
            await self.async_subprocess("xl", "destroy", self.vm.name)
        await asyncio.sleep(3)
        self.assertTrue(self.vm.is_halted())
        self.assertFalse(self.vm.is_running())
        await asyncio.sleep(10)
        self.assertTrue(
            self.domain_shutdown_received,
            "event not received after libvirt reconnection",
        )

    def test_142_libvirt_reconnect_invalidate_cache(self):
        vmname = self.make_vm_name("vm")
        self.vm = self.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name=vmname,
            template=self.app.default_template,
            label="red",
        )
        try:
            self.loop.run_until_complete(
                self._test_142_libvirt_reconnect_invalidate_cache()
            )
        finally:
            # If test fails, libvirt might keep domains that were already deleted
            # by the VMM.
            self.loop.run_until_complete(
                self.async_subprocess("systemctl", "restart", "virtxend")
            )

    def test_202_udev_block_exclude_default(self):
        """Check if VM images are excluded from udev parsing -
        default volume pool"""
        vmname = self.make_vm_name("appvm")

        self.vm = self.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name=vmname,
            template=self.app.default_template,
            label="red",
        )
        self.loop.run_until_complete(self.vm.create_on_disk())
        self.assertVolumesExcludedFromUdev(self.vm)

    def test_203_udev_block_exclude_varlibqubes(self):
        """Check if VM images are excluded from udev parsing -
        varlibqubes pool"""
        vmname = self.make_vm_name("appvm")

        self.vm = self.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name=vmname,
            template=self.app.default_template,
            label="red",
        )
        self.loop.run_until_complete(
            self.vm.create_on_disk(pool=self.app.pools["varlibqubes"])
        )
        self.assertVolumesExcludedFromUdev(self.vm)

    def test_204_udev_block_exclude_custom_file(self):
        """Check if VM images are excluded from udev parsing -
        custom file pool"""
        vmname = self.make_vm_name("appvm")

        pool_path = tempfile.mkdtemp(prefix="qubes-pool-", dir="/var/tmp")
        self.addCleanup(shutil.rmtree, pool_path)
        pool = self.loop.run_until_complete(
            self.app.add_pool("test-filep", dir_path=pool_path, driver="file")
        )

        self.vm = self.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name=vmname,
            template=self.app.default_template,
            label="red",
        )
        self.loop.run_until_complete(self.vm.create_on_disk(pool=pool))
        self.assertVolumesExcludedFromUdev(self.vm)

    def test_206_shutdown_paused(self):
        vmname = self.make_vm_name("vm")
        self.vm = self.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name=vmname,
            template=self.app.default_template,
            label="red",
        )
        self.loop.run_until_complete(self.vm.create_on_disk())
        self.loop.run_until_complete(self.vm.start())
        self.shutdown_paused(self.vm)

    def test_207_domain_start_prohibition(self):
        vmname = self.make_vm_name("compromised_vm")
        self.vm = self.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name=vmname,
            template=self.app.default_template,
            label="red",
        )
        self.loop.run_until_complete(self.vm.create_on_disk())
        with self.assertRaises(qubes.exc.QubesException):
            self.vm.features["prohibit-start"] = (
                "The qube is compromised and awaits forensic analysis"
            )
            self.loop.run_until_complete(self.vm.start())
        self.assertFalse(self.vm.is_running())

    def test_208_domain_start_cancellation(self):
        """Cancel the startup procedure when a termination power state, such as
        kill or shutdown, is requested."""
        self.loop.run_until_complete(self._domain_start_cancellation())

    async def _domain_start_cancellation(self):
        self.vm = self.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name=self.make_vm_name("pre-spawn-fail"),
            template=self.app.default_template,
            label="red",
        )
        await self.vm.create_on_disk()

        async def _kill_on_pre_spawn(*_args, **_kwargs):
            self.vm.log.info("domain-pre-spawn awaiting kill()")
            await self.vm.kill()
            self.vm.log.info("domain-pre-spawn completed kill()")

        def _fail_on_property_reset_start_time(*_args, **_kwargs):
            self.fail("Should not have reached this event")

        self.vm.add_handler("domain-pre-spawn", _kill_on_pre_spawn)
        self.vm.add_handler(
            "property-reset:start_time", _fail_on_property_reset_start_time
        )
        try:
            await self.vm.start()
        except asyncio.CancelledError:
            pass
        else:
            self.fail("didn't cancel start")
        self.assertFalse(self.vm.startup_lock.locked())
        self.assertTrue(self.vm.is_halted())
        self.assertTrue(self.vm in self.app.domains)

    async def _test_bootmode(self, tpl, vm):
        await tpl.start()
        await tpl.run_for_stdio(
            "cat > /etc/qubes/post-install.d/50-test.sh",
            input=b"""#!/bin/sh

qvm-features-request boot-mode.kernelopts.mode1="opt1=val1 opt2"
qvm-features-request boot-mode.name.mode1="Fancy name for mode 1"
qvm-features-request boot-mode.kernelopts.mode2="only-one-option-no-value"
qvm-features-request boot-mode.active=mode1
qvm-features-request boot-mode.appvm-default=mode2
         """,
            user="root",
        )
        await tpl.run_for_stdio(
            "chmod +x " "/etc/qubes/post-install.d/50-test.sh", user="root"
        )
        await tpl.run_service_for_stdio("qubes.PostInstall", user="root")
        await tpl.shutdown(wait=True)

        self.assertEqual(tpl.bootmode, "mode1")
        if tpl != vm:
            self.assertEqual(vm.bootmode, "mode2")
        await vm.start()
        cmdline = (await vm.run_for_stdio("cat /proc/cmdline"))[0].decode()
        if tpl != vm:
            self.assertIn("only-one-option-no-value", cmdline)
        else:
            self.assertIn("opt1=val1", cmdline)

    async def _test_bootmode_default_user(self, vm):
        await vm.start()
        await vm.run_for_stdio(
            "cat > /etc/qubes/post-install.d/50-test.sh",
            input=b"""#!/bin/sh

qvm-features-request boot-mode.kernelopts.defuser="opt2"
qvm-features-request boot-mode.name.defuser="Mode with default user"
qvm-features-request boot-mode.default-user.defuser="altuser"
qvm-features-request boot-mode.active="defuser"
         """,
            user="root",
        )
        await vm.run_for_stdio("useradd -m altuser", user="root")
        await vm.run_for_stdio(
            "chmod +x " "/etc/qubes/post-install.d/50-test.sh", user="root"
        )
        await vm.run_service_for_stdio("qubes.PostInstall", user="root")
        await vm.shutdown(wait=True)

        await vm.start()
        user_id = (await vm.run_for_stdio("id -un"))[0].decode()
        self.assertEqual(user_id.strip(), "altuser")

    def test_210_bootmode_template(self):
        self.test_template = self.app.add_new_vm(
            qubes.vm.templatevm.TemplateVM,
            name=self.make_vm_name("tpl"),
            label="red",
        )
        self.test_template.clone_properties(self.app.default_template)
        self.test_template.features.update(self.app.default_template.features)
        self.test_template.tags.update(self.app.default_template.tags)
        self.loop.run_until_complete(
            self.test_template.clone_disk_files(self.app.default_template)
        )
        self.vm = self.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name=self.make_vm_name("vm"),
            template=self.test_template,
            label="red",
        )
        self.loop.run_until_complete(self.vm.create_on_disk())
        self.app.save()
        self.loop.run_until_complete(
            self._test_bootmode(self.test_template, self.vm)
        )

    def test_211_bootmode_standalone(self):
        self.vm = self.app.add_new_vm(
            qubes.vm.standalonevm.StandaloneVM,
            name=self.make_vm_name("vm"),
            label="red",
        )
        self.vm.clone_properties(self.app.default_template)
        self.vm.features.update(self.app.default_template.features)
        self.loop.run_until_complete(
            self.vm.clone_disk_files(self.app.default_template)
        )
        self.app.save()
        self.loop.run_until_complete(self._test_bootmode(self.vm, self.vm))

    def test_212_bootmode_default_user(self):
        self.vm = self.app.add_new_vm(
            qubes.vm.standalonevm.StandaloneVM,
            name=self.make_vm_name("vm"),
            label="red",
        )
        self.vm.clone_properties(self.app.default_template)
        self.vm.features.update(self.app.default_template.features)
        self.loop.run_until_complete(
            self.vm.clone_disk_files(self.app.default_template)
        )
        self.app.save()
        self.loop.run_until_complete(self._test_bootmode_default_user(self.vm))

    def test_300_deferred_template(self) -> None:
        self.loop.run_until_complete(self._test_300_deferred_template())

    async def _test_300_deferred_template(self) -> None:
        appvm = self.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name=self.make_vm_name("appvm"),
            template=self.app.default_template,
            label="red",
        )
        await appvm.create_on_disk()
        await defer_tpl(test_case=self, qube=appvm)


class TC_01_Properties(qubes.tests.SystemTestCase):
    # pylint: disable=attribute-defined-outside-init
    def setUp(self):
        super(TC_01_Properties, self).setUp()
        self.init_default_template()
        self.vmname = self.make_vm_name("appvm")
        self.vm = self.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name=self.vmname,
            template=self.app.default_template,
            label="red",
        )
        self.loop.run_until_complete(self.vm.create_on_disk())
        self.addCleanup(self.cleanup_props)

    def cleanup_props(self):
        del self.vm

    def test_020_name_conflict_app(self):
        # TODO decide what exception should be here
        with self.assertRaises((qubes.exc.QubesException, ValueError)):
            self.vm2 = self.app.add_new_vm(
                qubes.vm.appvm.AppVM,
                name=self.vmname,
                template=self.app.default_template,
                label="red",
            )
            self.loop.run_until_complete(self.vm2.create_on_disk())

    def test_021_name_conflict_template(self):
        # TODO decide what exception should be here
        with self.assertRaises((qubes.exc.QubesException, ValueError)):
            self.vm2 = self.app.add_new_vm(
                qubes.vm.templatevm.TemplateVM, name=self.vmname, label="red"
            )
            self.loop.run_until_complete(self.vm2.create_on_disk())


class TC_03_QvmRevertTemplateChanges(qubes.tests.SystemTestCase):
    # pylint: disable=attribute-defined-outside-init

    def setUp(self):
        super(TC_03_QvmRevertTemplateChanges, self).setUp()
        if self.app.default_pool.driver == "file":
            self.skipTest("file pool does not support reverting")
        self.init_default_template()

    def cleanup_template(self):
        del self.test_template

    def setup_template(self):
        self.test_template = self.app.add_new_vm(
            qubes.vm.templatevm.TemplateVM,
            name=self.make_vm_name("pv-clone"),
            label="red",
        )
        self.addCleanup(self.cleanup_template)
        self.test_template.clone_properties(self.app.default_template)
        self.test_template.features.update(self.app.default_template.features)
        self.test_template.tags.update(self.app.default_template.tags)
        self.loop.run_until_complete(
            self.test_template.clone_disk_files(self.app.default_template)
        )
        self.test_template.volumes["root"].revisions_to_keep = 3
        self.app.save()

    def get_rootimg_checksum(self):
        path = self.loop.run_until_complete(
            self.test_template.storage.export("root")
        )
        try:
            return (
                subprocess.check_output(["sha1sum", path])
                .decode()
                .split(" ")[0]
            )
        finally:
            self.loop.run_until_complete(
                self.test_template.storage.export_end("root", path)
            )

    def _do_test(self):
        checksum_before = self.get_rootimg_checksum()
        self.loop.run_until_complete(self.test_template.start())
        self.loop.run_until_complete(self.wait_for_session(self.test_template))
        self.shutdown_and_wait(self.test_template)
        checksum_changed = self.get_rootimg_checksum()
        if checksum_before == checksum_changed:
            self.log.warning(
                "template not modified, test result will be " "unreliable"
            )
        self.assertNotEqual(self.test_template.volumes["root"].revisions, {})
        revert_cmd = ["qvm-volume", "revert", self.test_template.name + ":root"]
        p = self.loop.run_until_complete(
            asyncio.create_subprocess_exec(*revert_cmd)
        )
        self.loop.run_until_complete(p.wait())
        self.assertEqual(p.returncode, 0)
        del p

        checksum_after = self.get_rootimg_checksum()
        self.assertEqual(checksum_before, checksum_after)

    def test_000_revert_linux(self):
        """
        Test qvm-revert-template-changes for PV template
        """
        self.setup_template()
        self._do_test()

    @unittest.skip("TODO: some non-linux system")
    def test_001_revert_non_linux(self):
        """
        Test qvm-revert-template-changes for HVM template
        """
        # TODO: have some system there, so the root.img will get modified
        self.setup_template()
        self._do_test()


class TC_30_Gui_daemon(qubes.tests.SystemTestCase):
    def setUp(self):
        super(TC_30_Gui_daemon, self).setUp()
        self.init_default_template()

    async def _test_clipboard(
        self,
        test_string,
        set_features=None,
        expect_content=None,
        expect_source_name=None,
    ):
        if test_string.endswith("\n"):
            # avoid final newline, zenity strips it
            test_string = test_string[:-1] + "c"
        testvm1 = self.app.add_new_vm(
            qubes.vm.appvm.AppVM, name=self.make_vm_name("vm1"), label="red"
        )
        await testvm1.create_on_disk()
        testvm2 = self.app.add_new_vm(
            qubes.vm.appvm.AppVM, name=self.make_vm_name("vm2"), label="red"
        )
        await testvm2.create_on_disk()
        self.app.save()

        for feature, value in (set_features or {}).items():
            testvm1.features[feature] = value

        await asyncio.gather(testvm1.start(), testvm2.start())
        await asyncio.gather(
            self.wait_for_session(testvm1), self.wait_for_session(testvm2)
        )
        p = await testvm1.run("cat > /tmp/source.txt", stdin=subprocess.PIPE)
        await p.communicate(test_string.encode())
        window_title = "user@{}".format(testvm1.name)
        p = await testvm1.run(
            "zenity --text-info "
            "--filename=/tmp/source.txt "
            "--editable "
            "--title={}".format(window_title)
        )

        await self.wait_for_window_coro(window_title)
        await asyncio.sleep(5)

        # second xdotool call because type --terminator do not work (SEGV)
        # additionally do not use search here, so window stack will be empty
        # and xdotool will use XTEST instead of generating events manually -
        # this will be much better - at least because events will have
        # correct timestamp (so gui-daemon would not drop the copy request)
        subprocess.check_call(["xdotool", "key", "ctrl+a", "ctrl+c"])
        # wait a bit to let the zenity actually copy
        await asyncio.sleep(5)
        metadata_path = "/var/run/qubes/qubes-clipboard.bin.metadata"
        try:
            old_mtime = os.stat(metadata_path).st_mtime_ns
        except FileNotFoundError:
            old_mtime = None
        subprocess.check_call(["xdotool", "key", "ctrl+shift+c"])
        # zenity must stay open until the qube has sent its clipboard
        for _ in range(10):
            try:
                if os.stat(metadata_path).st_mtime_ns != old_mtime:
                    with open(metadata_path, "r") as meta:
                        metadata = json.load(meta)
                    if (
                        metadata["copy_action"]
                        and metadata["vmname"] == testvm1.name
                    ):
                        break
            except (OSError, ValueError):
                # not written yet, or caught while being written
                pass
            await asyncio.sleep(0.1)
        else:
            self.fail("Clipboard copy operation failed - no copy recorded")
        subprocess.check_call(["xdotool", "key", "Escape"])

        try:
            await asyncio.wait_for(p.communicate(), 5)
        except TimeoutError:
            # this kills only the qrexec-client process, not zenity itself,
            # but it's good enough for the test
            p.terminate()
            await p.wait()

        clipboard_content = (
            open("/var/run/qubes/qubes-clipboard.bin", "r").read().strip()
        )

        if expect_content is not None:
            test_string = expect_content
        self.assertEqual(
            clipboard_content,
            test_string,
            "Clipboard copy operation failed - content",
        )
        if expect_source_name is None:
            expect_source_name = testvm1.name
        clipboard_source = (
            open("/var/run/qubes/qubes-clipboard.bin.source", "r")
            .read()
            .strip()
        )
        self.assertEqual(
            clipboard_source,
            expect_source_name,
            "Clipboard copy operation failed - owner",
        )

        # Then paste it to the other window
        window_title = "user@{}".format(testvm2.name)
        p = await testvm2.run(
            "zenity --text-info --editable --title={} > /tmp/test.txt".format(
                window_title
            )
        )
        await self.wait_for_window_coro(window_title)

        subprocess.check_call(
            [
                "xdotool",
                "key",
                "--delay",
                "100",
                "ctrl+shift+v",
                "ctrl+v",
                "Return",
                "alt+o",
            ]
        )
        await p.wait()

        # And compare the result
        test_output, _ = await testvm2.run_for_stdio("cat /tmp/test.txt")
        self.assertEqual(test_string, test_output.strip().decode("ascii"))

        clipboard_content = (
            open("/var/run/qubes/qubes-clipboard.bin", "r").read().strip()
        )
        self.assertEqual(
            clipboard_content, "", "Clipboard not wiped after paste - content"
        )
        clipboard_source = (
            open("/var/run/qubes/qubes-clipboard.bin.source", "r")
            .read()
            .strip()
        )
        self.assertEqual(
            clipboard_source, "", "Clipboard not wiped after paste - owner"
        )

    async def _test_clipboard_image(self, width, height):
        rgba = bytes((i * 7) % 256 for i in range(width * height * 4))

        testvm1 = self.app.add_new_vm(
            qubes.vm.appvm.AppVM, name=self.make_vm_name("vm1"), label="red"
        )
        await testvm1.create_on_disk()
        testvm2 = self.app.add_new_vm(
            qubes.vm.appvm.AppVM, name=self.make_vm_name("vm2"), label="red"
        )
        await testvm2.create_on_disk()
        self.app.save()

        await asyncio.gather(testvm1.start(), testvm2.start())
        await asyncio.gather(
            self.wait_for_session(testvm1), self.wait_for_session(testvm2)
        )
        try:
            await testvm1.run_for_stdio("command -v xclip")
        except subprocess.CalledProcessError:
            self.skipTest("xclip not installed in the template")

        await testvm1.run_for_stdio(
            "gm convert -size {}x{} -depth 8 rgba:- /tmp/test.png".format(
                width, height
            ),
            input=rgba,
        )

        # xclip keeps owning the selection until it is killed
        clip = await testvm1.run(
            "xclip -quiet -selection clipboard -t image/png -i /tmp/test.png"
        )
        window_title = "user@{}".format(testvm1.name)
        zenity = await testvm1.run(
            "zenity --info --title={} --text=image".format(window_title)
        )
        await self.wait_for_window_coro(window_title)
        await asyncio.sleep(2)
        subprocess.check_call(["xdotool", "key", "ctrl+shift+c"])
        await asyncio.sleep(2)
        zenity.terminate()
        await zenity.wait()

        with open("/var/run/qubes/qubes-clipboard.bin.image", "rb") as image:
            self.assertEqual(
                image.read(), rgba, "Clipboard image copy failed - content"
            )
        with open("/var/run/qubes/qubes-clipboard.bin.metadata", "r") as meta:
            metadata = json.loads(meta.read())
        self.assertEqual(metadata["data_type"], 1)
        self.assertEqual(metadata["image_width"], width)
        self.assertEqual(metadata["image_height"], height)
        self.assertEqual(metadata["sent_size"], len(rgba))
        if os.path.exists("/var/run/qubes/qubes-clipboard.bin"):
            self.assertEqual(
                open("/var/run/qubes/qubes-clipboard.bin", "r").read(),
                "",
                "Text clipboard not wiped after image copy",
            )

        # Then paste it to the other qube
        window_title = "user@{}".format(testvm2.name)
        zenity = await testvm2.run(
            "zenity --info --title={} --text=image".format(window_title)
        )
        await self.wait_for_window_coro(window_title)
        await asyncio.sleep(2)
        subprocess.check_call(["xdotool", "key", "ctrl+shift+v"])
        await asyncio.sleep(2)

        pasted_png, _ = await testvm2.run_for_stdio(
            "xclip -selection clipboard -t image/png -o"
        )
        zenity.terminate()
        await zenity.wait()
        if clip.returncode is None:
            clip.terminate()
        await clip.wait()

        pasted, _ = await testvm2.run_service_for_stdio(
            "qubes.GetImageRGBA", input=b"-\n" + pasted_png
        )
        size, pixels = pasted.split(b"\n", 1)
        self.assertEqual(size, b"%d %d" % (width, height))
        self.assertEqual(pixels, rgba, "Clipboard image paste failed")

        self.assertEqual(
            open("/var/run/qubes/qubes-clipboard.bin.image", "rb").read(),
            b"",
            "Clipboard image not wiped after paste",
        )

    @unittest.skipUnless(
        spawn.find_executable("xdotool"), "xdotool not installed"
    )
    def test_003_clipboard_image(self):
        self.loop.run_until_complete(self._test_clipboard_image(64, 32))

    @unittest.skipUnless(
        spawn.find_executable("xdotool"), "xdotool not installed"
    )
    def test_004_clipboard_image_incr(self):
        # large enough to be transferred with the X11 INCR protocol
        self.loop.run_until_complete(self._test_clipboard_image(512, 512))

    @unittest.skipUnless(
        spawn.find_executable("xdotool"), "xdotool not installed"
    )
    def test_000_clipboard(self):
        test_string = "test123"
        self.loop.run_until_complete(self._test_clipboard(test_string))

    @unittest.skipUnless(
        spawn.find_executable("xdotool"), "xdotool not installed"
    )
    def test_001_clipboard_64k(self):
        test_string = "test123ab\n" * 6400
        self.loop.run_until_complete(self._test_clipboard(test_string))

    @unittest.skipUnless(
        spawn.find_executable("xdotool"), "xdotool not installed"
    )
    def test_002_clipboard_200k_truncated(self):
        test_string = "test123ab\n" * 20000
        self.loop.run_until_complete(
            self._test_clipboard(
                test_string, expect_content="", expect_source_name=""
            )
        )

    @unittest.skipUnless(
        spawn.find_executable("xdotool"), "xdotool not installed"
    )
    def test_002_clipboard_200k(self):
        test_string = "test123ab\n" * 20000
        self.loop.run_until_complete(
            self._test_clipboard(
                test_string, set_features={"gui-max-clipboard-size": 200_000}
            )
        )

    @unittest.skipUnless(
        spawn.find_executable("xdotool"), "xdotool not installed"
    )
    def test_002_clipboard_300k(self):
        test_string = "test123ab\n" * 30000
        self.loop.run_until_complete(
            self._test_clipboard(
                test_string,
                expect_content="Qube clipboard size over 256KiB and X11 INCR "
                "protocol support is not implemented!",
            )
        )


class TC_05_StandaloneVMMixin(object):
    def setUp(self):
        super(TC_05_StandaloneVMMixin, self).setUp()
        self.init_default_template(self.template)

    def test_000_create_start(self):
        self.testvm1 = self.app.add_new_vm(
            qubes.vm.standalonevm.StandaloneVM,
            name=self.make_vm_name("vm1"),
            label="red",
        )
        self.testvm1.features.update(self.app.default_template.features)
        self.loop.run_until_complete(
            self.testvm1.clone_disk_files(self.app.default_template)
        )
        self.app.save()
        self.loop.run_until_complete(self.testvm1.start())
        self.assertEqual(self.testvm1.get_power_state(), "Running")

    def test_100_resize_root_img(self):
        self.testvm1 = self.app.add_new_vm(
            qubes.vm.standalonevm.StandaloneVM,
            name=self.make_vm_name("vm1"),
            label="red",
        )
        self.testvm1.features.update(self.app.default_template.features)
        self.loop.run_until_complete(
            self.testvm1.clone_disk_files(self.app.default_template)
        )
        self.app.save()
        try:
            self.loop.run_until_complete(
                self.testvm1.storage.resize(
                    self.testvm1.volumes["root"], 30 * 1024**3
                )
            )
        except (
            subprocess.CalledProcessError,
            qubes.exc.StoragePoolException,
        ) as e:
            # exception object would leak VM reference
            self.fail(str(e))
        self.assertEqual(self.testvm1.volumes["root"].size, 30 * 1024**3)
        self.loop.run_until_complete(self.testvm1.start())
        # new_size in 1k-blocks
        new_size, _ = self.loop.run_until_complete(
            self.testvm1.run_for_stdio("df --output=size /|tail -n 1")
        )
        # some safety margin for FS metadata
        self.assertGreater(int(new_size.strip()), 29 * 1024**2)

    def test_101_resize_root_img_online(self):
        self.testvm1 = self.app.add_new_vm(
            qubes.vm.standalonevm.StandaloneVM,
            name=self.make_vm_name("vm1"),
            label="red",
        )
        self.testvm1.features["qrexec"] = True
        self.loop.run_until_complete(
            self.testvm1.clone_disk_files(self.app.default_template)
        )
        self.testvm1.features.update(self.app.default_template.features)
        self.app.save()
        self.loop.run_until_complete(self.testvm1.start())
        try:
            self.loop.run_until_complete(
                self.testvm1.storage.resize(
                    self.testvm1.volumes["root"], 30 * 1024**3
                )
            )
        except (
            subprocess.CalledProcessError,
            qubes.exc.StoragePoolException,
        ) as e:
            # exception object would leak VM reference
            self.fail(str(e))
        self.assertEqual(self.testvm1.volumes["root"].size, 30 * 1024**3)
        # new_size in 1k-blocks
        new_size, _ = self.loop.run_until_complete(
            self.testvm1.run_for_stdio("df --output=size /|tail -n 1")
        )
        # some safety margin for FS metadata
        self.assertGreater(int(new_size.strip()), 19 * 1024**2)


class TC_06_TemplateVMMixin(object):
    def setUp(self):
        super().setUp()
        self.init_default_template(self.template)

    def test_100_resize_root_offline(self):
        self.tpl = self.app.add_new_vm(
            qubes.vm.templatevm.TemplateVM,
            name=self.make_vm_name("tpl"),
            label="red",
        )
        self.tpl.features.update(self.app.default_template.features)
        self.loop.run_until_complete(
            self.tpl.clone_disk_files(self.app.default_template)
        )
        self.testvm1 = self.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name=self.make_vm_name("vm1"),
            label="red",
            template=self.tpl,
        )
        self.loop.run_until_complete(self.testvm1.create_on_disk())
        self.app.save()
        try:
            self.loop.run_until_complete(
                self.tpl.storage.resize(self.tpl.volumes["root"], 30 * 1024**3)
            )
        except (
            subprocess.CalledProcessError,
            qubes.exc.StoragePoolException,
        ) as e:
            # exception object would leak VM reference
            self.fail(str(e))
        self.assertEqual(self.tpl.volumes["root"].size, 30 * 1024**3)
        # First check AppVM before template is started
        self.loop.run_until_complete(self.testvm1.start())
        # new_size in 1k-blocks
        new_size, _ = self.loop.run_until_complete(
            self.testvm1.run_for_stdio("df --output=size /|tail -n 1")
        )
        # some safety margin for FS metadata
        self.assertGreater(int(new_size.strip()), 19 * 1024**2)

        # Then start the template
        self.loop.run_until_complete(self.tpl.start())
        # new_size in 1k-blocks
        new_size, _ = self.loop.run_until_complete(
            self.tpl.run_for_stdio("df --output=size /|tail -n 1")
        )
        # some safety margin for FS metadata
        self.assertGreater(int(new_size.strip()), 19 * 1024**2)


def create_testcases_for_templates():
    yield from qubes.tests.create_testcases_for_templates(
        "TC_05_StandaloneVM",
        TC_05_StandaloneVMMixin,
        qubes.tests.SystemTestCase,
        module=sys.modules[__name__],
    )
    yield from qubes.tests.create_testcases_for_templates(
        "TC_06_TemplateVMMixin",
        TC_06_TemplateVMMixin,
        qubes.tests.SystemTestCase,
        module=sys.modules[__name__],
    )


def load_tests(loader, tests, pattern):
    tests.addTests(loader.loadTestsFromNames(create_testcases_for_templates()))

    return tests


qubes.tests.maybe_create_testcases_on_import(create_testcases_for_templates)

# vim: ts=4 sw=4 et
