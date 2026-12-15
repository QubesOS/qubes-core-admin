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

"""Basic tests. Those doing only what an Admin API client can do use the system
qubesd, with the admin_app and make_vm fixtures of qubesadmin.tests.integ.
Those looking at qubesd internals, like events, libvirt objects or storage
objects, run a private qubesd with the private_qubesd fixture."""

import asyncio
import json
import logging
import os
import shutil
import subprocess
import tempfile
import unittest
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, NoReturn, TypedDict

import pytest
import pytest_asyncio

import qubes
import qubes.exc
import qubes.firewall
import qubes.tests
import qubes.storage
import qubes.vm.appvm
import qubes.vm.qubesvm
import qubes.vm.templatevm
from qubes import Qubes
from qubes.tests import AnyVM
from qubes.tests.plugin import PrivateQubesd, ServiceProc
from qubes.vm.qubesvm import QubesVM
from qubes.vm.templatevm import TemplateVM

if TYPE_CHECKING:
    from qubesadmin.tests.integ import AsyncQubes, AsyncVM, MakeVM

# pylint: disable=redefined-outer-name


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


class DeferTplCase(unittest.TestCase):
    """What defer_tpl() needs of a test case, on a private qubesd"""

    __test__ = False

    def __init__(
        self,
        app: Qubes,
        log: logging.Logger,
        make_vm_name: Callable[[str], str],
        start_vm: Callable[[QubesVM], Awaitable[None]],
    ) -> None:
        super().__init__()
        self.app = app
        self.log = log
        self.make_vm_name = make_vm_name
        self.start_vm = start_vm


def _vmprefix() -> str:
    """Name prefix of the system qubesd's test qubes, which are removed
    after each test"""
    import qubesadmin.tests.integ

    return qubesadmin.tests.integ.VMPREFIX


needs_xdotool = pytest.mark.skipif(
    not shutil.which("xdotool"), reason="xdotool not installed"
)


@pytest.fixture
def qubesd(
    private_qubesd: PrivateQubesd,
) -> PrivateQubesd:
    """Private qubesd, its default template the system default template"""
    private_qubesd.init_default_template()
    return private_qubesd


async def shutdown_and_wait(vm: QubesVM) -> None:
    """Shut a core-admin VM down. Fail on a timeout."""
    try:
        await vm.shutdown(wait=True, timeout=vm.shutdown_timeout)
    except qubes.exc.QubesException:
        pytest.fail("Timeout while waiting for VM {} shutdown".format(vm.name))


async def boot_iso_and_halt(vm: "AsyncVM", iso_path: str) -> None:
    """Start a VM of the system qubesd from an ISO with qvm-start, type 'halt'
    in its window and check that it stops"""
    # start the VM using qvm-start tool, to test --cdrom option there
    p = await asyncio.create_subprocess_exec(
        "qvm-start",
        "--cdrom=dom0:" + iso_path,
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
    subprocess.check_call(
        [
            "xdotool",
            "search",
            "--name",
            vm.name,
            "type",
            "--window",
            "%1",
            "halt\r",
        ]
    )
    for _ in range(10):
        if not vm.is_running():
            break
        await asyncio.sleep(1)
    assert not vm.is_running()


def _destroy_on_domain_start(
    vm: QubesVM, event: str, **_kwargs: object
) -> None:
    # pylint: disable=unused-argument
    """Simulate domain crash just after startup"""
    vm.libvirt_domain.destroy()


def check_udev_for_uuid(uuid_value: str) -> None:
    """Fail if dom0 udev parsed a filesystem with the given UUID"""
    udev_data_path = "/run/udev/data"
    for udev_item in os.listdir(udev_data_path):
        # check only block devices
        if not udev_item.startswith("b"):
            continue
        with open(
            os.path.join(udev_data_path, udev_item), encoding="utf-8"
        ) as udev_file:
            assert uuid_value not in udev_file.read(), (
                "udev parsed filesystem UUID! " + udev_item
            )


async def assert_volumes_excluded_from_udev(vm: AnyVM) -> None:
    """Check that dom0 udev does not parse the private volume of a VM, after
    its first boot and after a restart"""
    # first boot, mkfs private volume
    await vm.start()
    await qubes.tests.wait_for_session(vm)
    # get private volume UUID
    private_uuid, _ = await vm.run_for_stdio(
        "blkid -o value /dev/xvdb", user="root"
    )
    private_uuid = private_uuid.decode().splitlines()[0]

    # now check if dom0 udev know about it - it shouldn't
    check_udev_for_uuid(private_uuid)

    # now restart the VM and check again
    await vm.shutdown(wait=True)
    await vm.start()

    check_udev_for_uuid(private_uuid)


async def _test_bootmode(tpl: "AsyncVM", vm: "AsyncVM") -> None:
    """Check that boot modes requested by tpl set the boot mode of tpl and vm
    and their kernel options.
    """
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
        "chmod +x /etc/qubes/post-install.d/50-test.sh", user="root"
    )
    await tpl.run_service_for_stdio("qubes.PostInstall", user="root")
    await tpl.shutdown(wait=True)

    assert tpl.bootmode == "mode1"
    if tpl != vm:
        assert vm.bootmode == "mode2"
    await vm.start()
    cmdline = (await vm.run_for_stdio("cat /proc/cmdline"))[0].decode()
    if tpl != vm:
        assert "only-one-option-no-value" in cmdline
    else:
        assert "opt1=val1" in cmdline


async def _test_bootmode_default_user(
    vm: "AsyncVM",
) -> None:
    """Check that a boot mode with a default user makes vm run commands as that
    user.
    """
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
        "chmod +x /etc/qubes/post-install.d/50-test.sh", user="root"
    )
    await vm.run_service_for_stdio("qubes.PostInstall", user="root")
    await vm.shutdown(wait=True)

    await vm.start()
    user_id = (await vm.run_for_stdio("id -un"))[0].decode()
    assert user_id.strip() == "altuser"


class _RaceState(TypedDict):
    """What the handlers of test_201_shutdown_event_race saw"""

    failure_reason: str | None
    shutdown_handled: bool


class TC_00_Basic:
    __test__ = True

    # pylint: disable=protected-access

    async def test_000_qubes_create(self, qubesd: PrivateQubesd) -> None:
        assert isinstance(qubesd.app, qubes.Qubes)

    async def test_040_qdb_watch(self, qubesd: PrivateQubesd) -> None:
        flag: set[bool] = set()

        def handler(vm: QubesVM, event: str, path: str) -> None:
            # pylint: disable=unused-argument
            if path == "/test-watch-path":
                flag.add(True)

        vm = qubesd.app.domains[0]
        vm.watch_qdb_path("/test-watch-path")
        vm.add_handler("domain-qdb-change:/test-watch-path", handler)
        try:
            assert not flag
            vm.untrusted_qdb.write("/test-watch-path", "test-value")
            await asyncio.sleep(0.1)
            assert flag
        finally:
            vm.remove_handler("domain-qdb-change:/test-watch-path", handler)

    async def test_100_qvm_create(self, qubesd: PrivateQubesd) -> None:
        app = qubesd.app
        vmname = qubesd.make_vm_name("appvm")

        vm = app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name=vmname,
            template=app.default_template,
            label="red",
        )

        assert vm is not None
        assert vm.name == vmname
        assert vm.template == app.default_template
        await vm.create_on_disk()
        await vm.storage.verify()

    @needs_xdotool
    async def test_120_start_standalone_with_cdrom_dom0(
        self, make_vm: "MakeVM"
    ) -> None:
        # no template: empty disks, the VM can only boot from the ISO
        vm = await make_vm(
            "appvm", cls="StandaloneVM", kernel=None, virt_mode="hvm"
        )
        iso_path = await asyncio.to_thread(qubes.tests.create_bootable_iso)
        try:
            await boot_iso_and_halt(vm, iso_path)
        finally:
            os.unlink(iso_path)

    @needs_xdotool
    async def test_121_start_uefi(self, make_vm: "MakeVM") -> None:
        vm = await make_vm(
            "appvm", cls="StandaloneVM", kernel=None, virt_mode="hvm"
        )
        vm.features["uefi"] = "1"
        iso_path = await asyncio.to_thread(qubes.tests.create_bootable_iso)
        try:
            await boot_iso_and_halt(vm, iso_path)
        finally:
            os.unlink(iso_path)

    async def test_130_autostart_disable_on_remove(
        self,
        admin_app: "AsyncQubes",
        make_vm: "MakeVM",
    ) -> None:
        import qubesadmin.tests.integ

        vm = await make_vm("vm")
        vm.autostart = True
        service = (
            "/etc/systemd/system/multi-user.target.wants/"
            "qubes-vm@{}.service".format(vm.name)
        )
        assert os.path.exists(
            service
        ), "systemd service not enabled by autostart=True"
        await qubesadmin.tests.integ.remove_vms(admin_app, [vm])
        assert not os.path.exists(
            service
        ), "systemd service not disabled on domain remove"

    async def test_140_libvirt_events_reconnect(
        self, qubesd: PrivateQubesd
    ) -> None:
        app = qubesd.app
        vmname = qubesd.make_vm_name("vm")

        vm = app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name=vmname,
            template=app.default_template,
            label="red",
        )
        await vm.create_on_disk()
        await vm.start()
        p = await asyncio.create_subprocess_exec(
            "systemctl", "restart", "virtxend"
        )
        await p.communicate()
        # check if events still works
        paused: list[bool] = []

        def on_domain_paused(vm: QubesVM, event: str, **kwargs: object) -> None:
            # pylint: disable=unused-argument
            paused.append(True)

        vm.add_handler("domain-paused", on_domain_paused)
        try:
            await vm.pause()
            await vm.kill()
            await asyncio.sleep(1)
        finally:
            vm.remove_handler("domain-paused", on_domain_paused)
        assert paused, "event not received after libvirt restart"

    async def test_141_libvirt_objects_reconnect(
        self, qubesd: PrivateQubesd
    ) -> None:
        app = qubesd.app

        # make sure libvirt object is cached
        app.domains[0].libvirt_domain.isActive()
        p = await asyncio.create_subprocess_exec(
            "systemctl", "restart", "virtxend"
        )
        await p.communicate()
        # trigger reconnect
        app.vmm.libvirt_conn.getHostname()

        # check if vm object still works
        app.domains[0].libvirt_domain.isActive()

    async def test_200_shutdown_event_race(self, qubesd: PrivateQubesd) -> None:
        """Regression test for 3164"""
        app = qubesd.app
        vmname = qubesd.make_vm_name("appvm")

        vm = app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name=vmname,
            template=app.default_template,
            label="red",
        )
        # help the luck a little - don't wait for qrexec to easier win the race
        vm.features["qrexec"] = False
        await vm.create_on_disk()
        # another way to help the luck a little - make sure the private
        # volume is first in dict - this way if any volume action fails,
        # it will be at or after private volume - not before (preventing
        # private volume action)
        old_volumes = vm.volumes
        vm.volumes = {"private": old_volumes.pop("private")}
        vm.volumes.update(old_volumes.items())
        del old_volumes

        await vm.start()

        # kill it the way it does not give a chance for domain-shutdown it
        # execute
        vm.libvirt_domain.destroy()

        # now, lets try to start the VM again, before domain-shutdown event
        # got handled (#3164), and immediately trigger second domain-shutdown
        vm.add_handler("domain-start", _destroy_on_domain_start)
        try:
            try:
                await vm.start()
            except asyncio.CancelledError:
                pass

            # and give a chance for both domain-shutdown handlers to execute
            await asyncio.sleep(1)
        finally:
            vm.remove_handler("domain-start", _destroy_on_domain_start)
        # if the above caused two domain-shutdown handlers being called
        # one after another, private volume is gone
        await vm.storage.verify()

    async def test_201_shutdown_event_race(self, qubesd: PrivateQubesd) -> None:
        """Regression test for 3164 - pure events edition"""
        app = qubesd.app
        vmname = qubesd.make_vm_name("appvm")

        vm = app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name=vmname,
            template=app.default_template,
            label="red",
        )
        # help the luck a little - don't wait for qrexec to easier win the race
        vm.features["qrexec"] = False
        await vm.create_on_disk()

        # do not throw exception from inside event handler - test framework
        # will not recover from it (various objects leaks)
        state: _RaceState = {"failure_reason": None, "shutdown_handled": False}

        def on_domain_pre_start(
            vm: QubesVM, event: str, **kwargs: object
        ) -> None:
            # pylint: disable=unused-argument
            """Simulate domain crash just after startup"""
            if not state["shutdown_handled"] and not state["failure_reason"]:
                state["failure_reason"] = (
                    "domain-shutdown event was not dispatched before "
                    "subsequent start"
                )
            state["shutdown_handled"] = False

        def on_domain_shutdown(
            vm: QubesVM, event: str, **kwargs: object
        ) -> None:
            # pylint: disable=unused-argument
            if state["shutdown_handled"] and not state["failure_reason"]:
                state["failure_reason"] = "domain-shutdown event received twice"
            state["shutdown_handled"] = True

        handlers = [("domain-shutdown", on_domain_shutdown)]
        vm.add_handler("domain-shutdown", on_domain_shutdown)
        try:
            await vm.start()

            if state["failure_reason"]:
                pytest.fail(state["failure_reason"])

            handlers.append(("domain-pre-start", on_domain_pre_start))
            vm.add_handler("domain-pre-start", on_domain_pre_start)

            # kill it the way it does not give a chance for domain-shutdown
            # it execute
            vm.libvirt_domain.destroy()

            # now, lets try to start the VM again, before domain-shutdown
            # event got handled (#3164), and immediately trigger second
            # domain-shutdown
            handlers.append(("domain-start", _destroy_on_domain_start))
            vm.add_handler("domain-start", _destroy_on_domain_start)
            try:
                await vm.start()
            except asyncio.CancelledError:
                pass

            if state["failure_reason"]:
                pytest.fail(state["failure_reason"])

            while vm.get_power_state() != "Halted":
                await asyncio.sleep(1)
            # and give a chance for both domain-shutdown handlers to execute
            await asyncio.sleep(3)
            # wait for running shutdown handler to complete
            await vm._domain_stopped_lock.acquire()
            vm._domain_stopped_lock.release()

            if state["failure_reason"]:
                pytest.fail(state["failure_reason"])

            assert state["shutdown_handled"], (
                "second domain-shutdown event was not dispatched after "
                "domain shutdown"
            )
        finally:
            for event, handler in handlers:
                vm.remove_handler(event, handler)

    async def test_202_udev_block_exclude_default(
        self, make_vm: "MakeVM"
    ) -> None:
        """Check if VM images are excluded from udev parsing -
        default volume pool"""
        vm = await make_vm("appvm")
        await assert_volumes_excluded_from_udev(vm)

    async def test_203_udev_block_exclude_varlibqubes(
        self, admin_app: "AsyncQubes"
    ) -> None:
        """Check if VM images are excluded from udev parsing -
        varlibqubes pool"""
        # make_vm cannot choose the pool; admin_app removes the qube too
        vm = await admin_app.add_new_vm(
            "AppVM",
            _vmprefix() + "appvm",
            "red",
            pool="varlibqubes",
        )
        vm.features["no-logs-cleanup"] = True
        await assert_volumes_excluded_from_udev(vm)

    async def test_204_udev_block_exclude_custom_file(
        self, qubesd: PrivateQubesd
    ) -> None:
        """Check if VM images are excluded from udev parsing -
        custom file pool"""
        app = qubesd.app
        vmname = qubesd.make_vm_name("appvm")

        pool_path = tempfile.mkdtemp(prefix="qubes-pool-", dir="/var/tmp")
        try:
            pool = await app.add_pool(
                "test-filep", dir_path=pool_path, driver="file"
            )

            vm = app.add_new_vm(
                qubes.vm.appvm.AppVM,
                name=vmname,
                template=app.default_template,
                label="red",
            )
            await vm.create_on_disk(pool=pool)
            await assert_volumes_excluded_from_udev(vm)
        finally:
            shutil.rmtree(pool_path)

    async def test_206_shutdown_paused(self, make_vm: "MakeVM") -> None:
        import qubesadmin.exc

        vm = await make_vm("vm")
        await vm.start()
        await vm.pause()
        with pytest.raises(qubesadmin.exc.QubesVMNotRunningError):
            await vm.shutdown(wait=True)
        try:
            await vm.shutdown(wait=True, force=True)
        except qubesadmin.exc.QubesException:
            pytest.fail(
                "Timeout while waiting for VM {} shutdown".format(vm.name)
            )

    async def test_207_domain_start_prohibition(
        self, make_vm: "MakeVM"
    ) -> None:
        import qubesadmin.exc

        vm = await make_vm("compromised_vm")
        vm.features["prohibit-start"] = (
            "The qube is compromised and awaits forensic analysis"
        )
        with pytest.raises(qubesadmin.exc.QubesException):
            await vm.start()
        assert not vm.is_running()

    async def test_208_domain_start_cancellation(
        self, qubesd: PrivateQubesd
    ) -> None:
        """Cancel the startup procedure when a termination power state, such as
        kill or shutdown, is requested."""
        app = qubesd.app
        vm = app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name=qubesd.make_vm_name("pre-spawn-fail"),
            template=app.default_template,
            label="red",
        )
        await vm.create_on_disk()

        async def _kill_on_pre_spawn(*_args: object, **_kwargs: object) -> None:
            vm.log.info("domain-pre-spawn awaiting kill()")
            await vm.kill()
            vm.log.info("domain-pre-spawn completed kill()")

        def _fail_on_property_reset_start_time(
            *_args: object, **_kwargs: object
        ) -> NoReturn:
            # not pytest.fail(): qubesd code may catch only Exception
            raise AssertionError("Should not have reached this event")

        vm.add_handler("domain-pre-spawn", _kill_on_pre_spawn)
        vm.add_handler(
            "property-reset:start_time", _fail_on_property_reset_start_time
        )
        try:
            try:
                await vm.start()
            except asyncio.CancelledError:
                pass
            else:
                pytest.fail("didn't cancel start")
            assert not vm.startup_lock.locked()
            assert vm.is_halted()
            assert vm in app.domains
        finally:
            vm.remove_handler("domain-pre-spawn", _kill_on_pre_spawn)
            vm.remove_handler(
                "property-reset:start_time", _fail_on_property_reset_start_time
            )

    async def test_210_bootmode_template(
        self,
        admin_app: "AsyncQubes",
        make_vm: "MakeVM",
    ) -> None:
        test_template = await admin_app.clone_vm(
            admin_app.default_template, _vmprefix() + "tpl"
        )
        vm = await make_vm("vm", template=test_template)
        await _test_bootmode(test_template, vm)

    async def test_211_bootmode_standalone(
        self, admin_app: "AsyncQubes"
    ) -> None:
        vm = await admin_app.clone_vm(
            admin_app.default_template,
            _vmprefix() + "vm",
            new_cls="StandaloneVM",
        )
        await _test_bootmode(vm, vm)

    async def test_212_bootmode_default_user(
        self, admin_app: "AsyncQubes"
    ) -> None:
        vm = await admin_app.clone_vm(
            admin_app.default_template,
            _vmprefix() + "vm",
            new_cls="StandaloneVM",
        )
        await _test_bootmode_default_user(vm)

    async def test_300_deferred_template(self, qubesd: PrivateQubesd) -> None:
        app = qubesd.app
        appvm = app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name=qubesd.make_vm_name("appvm"),
            template=app.default_template,
            label="red",
        )
        await appvm.create_on_disk()

        async def start_vm(vm: QubesVM) -> None:
            await vm.start()
            await qubes.tests.wait_for_session(vm, qubesd.log)

        await defer_tpl(
            test_case=DeferTplCase(
                app, qubesd.log, qubesd.make_vm_name, start_vm
            ),
            qube=appvm,
        )


@pytest_asyncio.fixture(loop_scope="session")
async def props_vm(
    make_vm: "MakeVM",
) -> "AsyncVM":
    """System qubesd: a test AppVM, whose name the tests try to reuse"""
    return await make_vm("appvm")


class TC_01_Properties:
    __test__ = True

    async def test_020_name_conflict_app(
        self,
        admin_app: "AsyncQubes",
        props_vm: "AsyncVM",
    ) -> None:
        import qubesadmin.exc

        with pytest.raises(
            qubesadmin.exc.QubesException, match="already exists"
        ):
            await admin_app.add_new_vm(
                "AppVM",
                name=props_vm.name,
                template=admin_app.default_template,
                label="red",
            )

    async def test_021_name_conflict_template(
        self,
        admin_app: "AsyncQubes",
        props_vm: "AsyncVM",
    ) -> None:
        import qubesadmin.exc

        with pytest.raises(
            qubesadmin.exc.QubesException, match="already exists"
        ):
            await admin_app.add_new_vm(
                "TemplateVM", name=props_vm.name, label="red"
            )


async def setup_revert_template(
    qubesd: PrivateQubesd,
) -> TemplateVM:
    """A clone of the default template, keeping 3 root revisions"""
    app = qubesd.app
    test_template = app.add_new_vm(
        qubes.vm.templatevm.TemplateVM,
        name=qubesd.make_vm_name("pv-clone"),
        label="red",
    )
    test_template.clone_properties(app.default_template)
    test_template.features.update(app.default_template.features)
    test_template.tags.update(app.default_template.tags)
    await test_template.clone_disk_files(app.default_template)
    test_template.volumes["root"].revisions_to_keep = 3
    app.save()
    return test_template


async def get_rootimg_checksum(
    test_template: TemplateVM,
) -> str:
    """Return the sha1sum of the root volume of test_template"""
    path = await test_template.storage.export("root")
    try:
        return (
            subprocess.check_output(["sha1sum", path])
            .decode()
            .split(" ", maxsplit=1)[0]
        )
    finally:
        await test_template.storage.export_end("root", path)


async def do_revert_test(
    qubesd: PrivateQubesd,
    test_template: TemplateVM,
) -> None:
    """Change the root volume of test_template, revert it with qvm-volume and
    check that it is back as before"""
    checksum_before = await get_rootimg_checksum(test_template)
    await test_template.start()
    await qubes.tests.wait_for_session(test_template, qubesd.log)
    await shutdown_and_wait(test_template)
    checksum_changed = await get_rootimg_checksum(test_template)
    if checksum_before == checksum_changed:
        qubesd.log.warning(
            "template not modified, test result will be unreliable"
        )
    assert test_template.volumes["root"].revisions != {}
    revert_cmd = ["qvm-volume", "revert", test_template.name + ":root"]
    p = await asyncio.create_subprocess_exec(*revert_cmd)
    await p.wait()
    assert p.returncode == 0
    del p

    checksum_after = await get_rootimg_checksum(test_template)
    assert checksum_before == checksum_after


@pytest.fixture
def revert_qubesd(
    qubesd: PrivateQubesd,
) -> PrivateQubesd:
    """Private qubesd. Skip the test if the default pool uses the file
    driver."""
    if qubesd.app.default_pool.driver == "file":
        pytest.skip("file pool does not support reverting")
    return qubesd


class TC_03_QvmRevertTemplateChanges:
    __test__ = True

    async def test_000_revert_linux(self, revert_qubesd: PrivateQubesd) -> None:
        """
        Test qvm-revert-template-changes for PV template
        """
        test_template = await setup_revert_template(revert_qubesd)
        await do_revert_test(revert_qubesd, test_template)

    @pytest.mark.skip(reason="TODO: some non-linux system")
    async def test_001_revert_non_linux(
        self, revert_qubesd: PrivateQubesd
    ) -> None:
        """
        Test qvm-revert-template-changes for HVM template
        """
        # TODO: have some system there, so the root.img will get modified
        test_template = await setup_revert_template(revert_qubesd)
        await do_revert_test(revert_qubesd, test_template)


def read_dom0_file(path: str, mode: str = "r") -> str | bytes:
    """Return the content of a dom0 file"""
    encoding = None if "b" in mode else "utf-8"
    with open(path, mode, encoding=encoding) as file:
        return file.read()


async def _test_clipboard(
    make_vm: "MakeVM",
    service_procs: list[ServiceProc],
    test_string: str,
    set_features: dict[str, object] | None = None,
    expect_content: str | None = None,
    expect_source_name: str | None = None,
) -> None:
    """Check that test_string copied from vm1 lands in the dom0 clipboard,
    pastes into vm2 and is then wiped.
    """
    if test_string.endswith("\n"):
        # avoid final newline, zenity strips it
        test_string = test_string[:-1] + "c"
    testvm1 = await make_vm("vm1")
    testvm2 = await make_vm("vm2")

    for feature, value in (set_features or {}).items():
        testvm1.features[feature] = value

    # one after the other: the Admin API helpers are not thread-safe
    await testvm1.start()
    await testvm2.start()
    await qubes.tests.wait_for_session(testvm1)
    await qubes.tests.wait_for_session(testvm2)
    p = await testvm1.run(
        "cat > /tmp/source.txt",
        stdin=subprocess.PIPE,
        stdout=None,
        stderr=None,
    )
    await p.communicate(test_string.encode())
    window_title = "user@{}".format(testvm1.name)
    p = await testvm1.run(
        "zenity --text-info "
        "--filename=/tmp/source.txt "
        "--editable "
        "--title={}".format(window_title),
        stdin=None,
        stdout=None,
        stderr=None,
    )
    service_procs.append(p)

    await qubes.tests.wait_for_window(window_title)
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
                metadata = json.loads(read_dom0_file(metadata_path))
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
        pytest.fail("Clipboard copy operation failed - no copy recorded")
    subprocess.check_call(["xdotool", "key", "Escape"])

    try:
        await asyncio.wait_for(p.communicate(), 5)
    except TimeoutError:
        # this kills only the qrexec-client process, not zenity itself,
        # but it's good enough for the test
        p.terminate()
        await p.wait()

    clipboard_content = read_dom0_file(
        "/var/run/qubes/qubes-clipboard.bin"
    ).strip()

    if expect_content is not None:
        test_string = expect_content
    assert (
        clipboard_content == test_string
    ), "Clipboard copy operation failed - content"
    if expect_source_name is None:
        expect_source_name = testvm1.name
    clipboard_source = read_dom0_file(
        "/var/run/qubes/qubes-clipboard.bin.source"
    ).strip()
    assert (
        clipboard_source == expect_source_name
    ), "Clipboard copy operation failed - owner"

    # Then paste it to the other window
    window_title = "user@{}".format(testvm2.name)
    p = await testvm2.run(
        "zenity --text-info --editable --title={} > /tmp/test.txt".format(
            window_title
        ),
        stdin=None,
        stdout=None,
        stderr=None,
    )
    service_procs.append(p)
    await qubes.tests.wait_for_window(window_title)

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
    assert test_string == test_output.strip().decode("ascii")

    clipboard_content = read_dom0_file(
        "/var/run/qubes/qubes-clipboard.bin"
    ).strip()
    assert clipboard_content == "", "Clipboard not wiped after paste - content"
    clipboard_source = read_dom0_file(
        "/var/run/qubes/qubes-clipboard.bin.source"
    ).strip()
    assert clipboard_source == "", "Clipboard not wiped after paste - owner"


async def _test_clipboard_image(
    make_vm: "MakeVM",
    service_procs: list[ServiceProc],
    width: int,
    height: int,
) -> None:
    """Check that an image of width by height copied from vm1 lands in the dom0
    clipboard, pastes into vm2 and is then wiped.
    """
    rgba = bytes((i * 7) % 256 for i in range(width * height * 4))

    testvm1 = await make_vm("vm1")
    testvm2 = await make_vm("vm2")

    # one after the other: the Admin API helpers are not thread-safe
    await testvm1.start()
    await testvm2.start()
    await qubes.tests.wait_for_session(testvm1)
    await qubes.tests.wait_for_session(testvm2)
    try:
        await testvm1.run_for_stdio("command -v xclip")
    except subprocess.CalledProcessError:
        pytest.skip("xclip not installed in the template")

    await testvm1.run_for_stdio(
        "gm convert -size {}x{} -depth 8 rgba:- /tmp/test.png".format(
            width, height
        ),
        input=rgba,
    )

    # xclip keeps owning the selection until it is killed
    clip = await testvm1.run(
        "xclip -quiet -selection clipboard -t image/png -i /tmp/test.png",
        stdin=None,
        stdout=None,
        stderr=None,
    )
    service_procs.append(clip)
    window_title = "user@{}".format(testvm1.name)
    zenity = await testvm1.run(
        "zenity --info --title={} --text=image".format(window_title),
        stdin=None,
        stdout=None,
        stderr=None,
    )
    service_procs.append(zenity)
    await qubes.tests.wait_for_window(window_title)
    await asyncio.sleep(2)
    subprocess.check_call(["xdotool", "key", "ctrl+shift+c"])
    await asyncio.sleep(2)
    zenity.terminate()
    await zenity.wait()

    assert (
        read_dom0_file("/var/run/qubes/qubes-clipboard.bin.image", "rb") == rgba
    ), "Clipboard image copy failed - content"
    metadata = json.loads(
        read_dom0_file("/var/run/qubes/qubes-clipboard.bin.metadata")
    )
    assert metadata["data_type"] == 1
    assert metadata["image_width"] == width
    assert metadata["image_height"] == height
    assert metadata["sent_size"] == len(rgba)
    if os.path.exists("/var/run/qubes/qubes-clipboard.bin"):
        assert (
            read_dom0_file("/var/run/qubes/qubes-clipboard.bin") == ""
        ), "Text clipboard not wiped after image copy"

    # Then paste it to the other qube
    window_title = "user@{}".format(testvm2.name)
    zenity = await testvm2.run(
        "zenity --info --title={} --text=image".format(window_title),
        stdin=None,
        stdout=None,
        stderr=None,
    )
    service_procs.append(zenity)
    await qubes.tests.wait_for_window(window_title)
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
    assert size == b"%d %d" % (width, height)
    assert pixels == rgba, "Clipboard image paste failed"

    assert (
        read_dom0_file("/var/run/qubes/qubes-clipboard.bin.image", "rb") == b""
    ), "Clipboard image not wiped after paste"


class TC_30_Gui_daemon:
    __test__ = True

    @needs_xdotool
    async def test_000_clipboard(
        self,
        make_vm: "MakeVM",
        service_procs: list[ServiceProc],
    ) -> None:
        test_string = "test123"
        await _test_clipboard(make_vm, service_procs, test_string)

    @needs_xdotool
    async def test_001_clipboard_64k(
        self,
        make_vm: "MakeVM",
        service_procs: list[ServiceProc],
    ) -> None:
        test_string = "test123ab\n" * 6400
        await _test_clipboard(make_vm, service_procs, test_string)

    @needs_xdotool
    async def test_002_clipboard_200k(
        self,
        make_vm: "MakeVM",
        service_procs: list[ServiceProc],
    ) -> None:
        test_string = "test123ab\n" * 20000
        await _test_clipboard(
            make_vm,
            service_procs,
            test_string,
            set_features={"gui-max-clipboard-size": 200_000},
        )

    @needs_xdotool
    async def test_002_clipboard_200k_truncated(
        self,
        make_vm: "MakeVM",
        service_procs: list[ServiceProc],
    ) -> None:
        test_string = "test123ab\n" * 20000
        await _test_clipboard(
            make_vm,
            service_procs,
            test_string,
            expect_content="",
            expect_source_name="",
        )

    @needs_xdotool
    async def test_002_clipboard_300k(
        self,
        make_vm: "MakeVM",
        service_procs: list[ServiceProc],
    ) -> None:
        test_string = "test123ab\n" * 30000
        await _test_clipboard(
            make_vm,
            service_procs,
            test_string,
            expect_content="Qube clipboard size over 256KiB and X11 INCR "
            "protocol support is not implemented!",
        )

    @needs_xdotool
    async def test_003_clipboard_image(
        self,
        make_vm: "MakeVM",
        service_procs: list[ServiceProc],
    ) -> None:
        await _test_clipboard_image(make_vm, service_procs, 64, 32)

    @needs_xdotool
    async def test_004_clipboard_image_incr(
        self,
        make_vm: "MakeVM",
        service_procs: list[ServiceProc],
    ) -> None:
        # large enough to be transferred with the X11 INCR protocol
        await _test_clipboard_image(make_vm, service_procs, 512, 512)


async def _new_standalone(admin_app: "AsyncQubes", template: str) -> "AsyncVM":
    """Create a StandaloneVM vm1 with the features and disks of a template"""
    return await admin_app.clone_vm(
        template, _vmprefix() + "vm1", new_cls="StandaloneVM"
    )


class TC_05_StandaloneVM:
    """Tests of a StandaloneVM cloned from the template under test."""

    __test__ = True

    async def test_000_create_start(
        self, admin_app: "AsyncQubes", template: str
    ) -> None:
        """Test that a StandaloneVM starts."""
        testvm1 = await _new_standalone(admin_app, template)
        await testvm1.start()
        assert testvm1.get_power_state() == "Running"

    async def test_100_resize_root_img(
        self, admin_app: "AsyncQubes", template: str
    ) -> None:
        """Test that the root filesystem uses the full size of a root volume
        grown while the qube is off.
        """
        testvm1 = await _new_standalone(admin_app, template)
        await asyncio.to_thread(testvm1.volumes["root"].resize, 20 * 1024**3)
        assert testvm1.volumes["root"].size == 20 * 1024**3
        await testvm1.start()
        # new_size in 1k-blocks
        new_size, _ = await testvm1.run_for_stdio(
            "df --output=size /|tail -n 1"
        )
        # some safety margin for FS metadata
        assert int(new_size.strip()) > 19 * 1024**2

    async def test_101_resize_root_img_online(
        self, admin_app: "AsyncQubes", template: str
    ) -> None:
        """Test that the root filesystem uses the full size of a root volume
        grown while the qube runs.
        """
        testvm1 = await _new_standalone(admin_app, template)
        if "qrexec" not in testvm1.features:
            testvm1.features["qrexec"] = True
        await testvm1.start()
        await asyncio.to_thread(testvm1.volumes["root"].resize, 20 * 1024**3)
        assert testvm1.volumes["root"].size == 20 * 1024**3
        # new_size in 1k-blocks
        new_size, _ = await testvm1.run_for_stdio(
            "df --output=size /|tail -n 1"
        )
        # some safety margin for FS metadata
        assert int(new_size.strip()) > 19 * 1024**2


# vim: ts=4 sw=4 et
