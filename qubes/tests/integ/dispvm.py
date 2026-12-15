#
# The Qubes OS Project, http://www.qubes-os.org
#
# Copyright (C) 2016 Marek Marczykowski-Górecki
#                                        <marmarek@invisiblethingslab.com>
# Copyright (C) 2025 Benjamin Grande <ben.grande.b@gmail.com>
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

"""Disposable tests. Those doing only what an Admin API client can do use
the system qubesd, with the admin_app and make_vm fixtures of
qubesadmin.tests.integ. Those looking at qubesd internals, like events,
preload state or memory checks, run a private qubesd with the private_qubesd
fixture."""

import asyncio
import contextlib
import grp
import logging
import os
import pwd
import shutil
import subprocess
import time
from collections.abc import AsyncIterator, Iterable, Iterator
from contextlib import suppress
from typing import IO, TYPE_CHECKING, Any
from unittest.mock import patch, mock_open

import pytest
import pytest_asyncio

import qubes.config
import qubes.exc
import qubes.tests
import qubes.vm.appvm
import qubes.vm.dispvm
import qubes.vm.standalonevm
from qubes import Qubes
from qubes.log import Formatter
from qubes.tests.integ.basic import DeferTplCase, defer_tpl
from qubes.tests.plugin import PrivateQubesd, ServiceProc
from qubes.vm.appvm import AppVM
from qubes.vm.dispvm import DispVM
from qubes.vm.qubesvm import QubesVM

if TYPE_CHECKING:
    import _typeshed
    from qubesadmin.tests.integ import AsyncQubes, AsyncVM, MakeVM

# pylint: disable=redefined-outer-name


def skip_whonix_gw(template: str | None) -> None:
    """Skip on templates that cannot be disposable templates"""
    if template and "whonix-g" in template:
        pytest.skip("whonix gateway is not supported as DisposableVM Template")


async def shutdown_and_wait(vm: QubesVM) -> None:
    """Shut a core-admin VM down. Fail on a timeout."""
    try:
        await vm.shutdown(wait=True, timeout=vm.shutdown_timeout)
    except qubes.exc.QubesException:
        pytest.fail("Timeout while waiting for VM {} shutdown".format(vm.name))


async def run_for_output(vm: "AsyncVM", cmd: str, user: str = "root") -> str:
    """Run a command in a VM and return its stripped stdout"""
    stdout, _ = await asyncio.wait_for(
        vm.run_for_stdio(cmd, user=user), timeout=30
    )
    return stdout.decode().strip()


@contextlib.contextmanager
def count_domain_add(
    app: Qubes,
) -> Iterator[list[None]]:
    """Return a list that gets an item for each qube added to the private
    app"""
    added: list[None] = []

    def handler(*_args: object, **_kwargs: object) -> None:
        added.append(None)

    app.add_handler("domain-add", handler)
    try:
        yield added
    finally:
        app.remove_handler("domain-add", handler)


@pytest_asyncio.fixture(loop_scope="session")
async def dispvm_testvm(
    make_vm: "MakeVM",
) -> "AsyncVM":
    """System qubesd: a test qube with a new default disposable template"""
    disp_base = await make_vm("dvm", template_for_dispvms=True)
    await disp_base.start()
    await qubes.tests.wait_for_session(disp_base)
    await disp_base.shutdown(wait=True)
    return await make_vm("vm", default_dispvm=disp_base)


@pytest_asyncio.fixture(loop_scope="session")
async def private_testvm(
    private_qubesd: PrivateQubesd,
) -> AsyncIterator[AppVM]:
    """Private qubesd: a test qube, and a new default disposable template"""
    app = private_qubesd.app
    private_qubesd.init_default_template()
    disp_base = app.add_new_vm(
        qubes.vm.appvm.AppVM,
        name=private_qubesd.make_vm_name("dvm"),
        label="red",
    )
    await disp_base.create_on_disk()
    disp_base.template_for_dispvms = True
    await disp_base.start()
    await qubes.tests.wait_for_session(disp_base, private_qubesd.log)
    await shutdown_and_wait(disp_base)
    app.default_dispvm = disp_base
    testvm = app.add_new_vm(
        qubes.vm.appvm.AppVM,
        name=private_qubesd.make_vm_name("vm"),
        label="red",
    )
    await testvm.create_on_disk()
    app.save()
    yield testvm
    app.default_dispvm = None


async def wait_for_dispvm_destroy(
    admin_app: "AsyncQubes", dispvm_name: str
) -> None:
    """Wait up to 20s for a disposable to be removed"""
    timeout = 20
    while dispvm_name in admin_app.domains:
        await asyncio.sleep(1)
        timeout -= 1
        if timeout <= 0:
            break


class TC_04_DispVM:
    __test__ = True

    async def test_002_cleanup(
        self,
        admin_app: "AsyncQubes",
        dispvm_testvm: "AsyncVM",
    ) -> None:
        testvm = dispvm_testvm
        await testvm.start()

        try:
            stdout, _ = await testvm.run_for_stdio(
                "qvm-run-vm --dispvm bash",
                input=b"echo test; qubesdb-read /name; echo ERROR\n",
            )
        except subprocess.CalledProcessError as err:
            pytest.fail(
                "qvm-run-vm failed with {} code, stderr: {}".format(
                    err.returncode, err.stderr
                )
            )
        lines = stdout.decode("ascii").splitlines()
        assert lines[0] == "test"
        dispvm_name = lines[1]
        # wait for actual DispVM destruction
        await wait_for_dispvm_destroy(admin_app, dispvm_name)
        assert dispvm_name not in admin_app.domains

    async def test_003_cleanup_destroyed(
        self,
        admin_app: "AsyncQubes",
        dispvm_testvm: "AsyncVM",
    ) -> None:
        """
        Check if DispVM is properly removed even if it terminated itself (#1660)
        :return:
        """
        testvm = dispvm_testvm

        await testvm.start()

        p = await testvm.run(
            "qvm-run-vm --dispvm bash; true",
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=None,
        )
        assert p.stdin is not None and p.stdout is not None
        p.stdin.write(b"qubesdb-read /name\n")
        p.stdin.write(b"echo ERROR\n")
        p.stdin.write(b"sudo poweroff\n")
        # do not close p.stdin on purpose - wait to automatic disconnect when
        #  domain is destroyed
        timeout = 80
        lines_task = asyncio.ensure_future(p.stdout.read())
        await asyncio.wait_for(p.wait(), timeout)
        await lines_task
        lines = lines_task.result().splitlines()
        assert lines, "No output received from DispVM"
        dispvm_name = lines[0].decode()
        assert dispvm_name != "ERROR"
        # qubesd removes it once it is destroyed
        await wait_for_dispvm_destroy(admin_app, dispvm_name)
        assert dispvm_name not in admin_app.domains

    async def test_010_failed_start(
        self,
        private_qubesd: PrivateQubesd,
        private_testvm: AppVM,
    ) -> None:
        """
        Check if DispVM doesn't (attempt to) start twice.
        :return:
        """
        app = private_qubesd.app
        testvm = private_testvm
        with count_domain_add(app) as added:
            # make it fail to start
            app.default_dispvm.memory = app.host.memory_total * 2

            await testvm.start()

            p = await testvm.run(
                "qvm-run-vm --dispvm true",
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
            )
            timeout = 120
            await asyncio.wait_for(p.communicate(), timeout)
            assert p.returncode == 126
            assert len(added) == 1

    async def test_011_failed_start_timeout(
        self,
        private_qubesd: PrivateQubesd,
        private_testvm: AppVM,
    ) -> None:
        """
        Check if DispVM doesn't (attempt to) start twice.
        :return:
        """
        app = private_qubesd.app
        testvm = private_testvm
        with count_domain_add(app) as added:
            # make it fail to start (timeout)
            app.default_dispvm.qrexec_timeout = 3

            await testvm.start()

            p = await testvm.run(
                "qvm-run-vm --dispvm true",
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
            )
            timeout = 120
            await asyncio.wait_for(p.communicate(), timeout)
            assert p.returncode == 126
            assert len(added) == 1


class DispVMHelpers:
    """The disposable templates of a test on the private qubesd, and the
    helpers to check their preloaded disposables"""

    def __init__(self, qubesd: PrivateQubesd, test_name: str) -> None:
        self.qubesd = qubesd
        self.app = qubesd.app
        self.log = qubesd.log
        self.test_name = test_name
        self.event_handler: dict[str, dict[str, int]] = {}
        self.handled_vms: list[QubesVM] = []
        self.adminvm = self.app.domains["dom0"]
        self.disp_base: AppVM
        self.disp_base_alt: AppVM
        self.preload_cmd: list[str]

    async def start_vm(self, vm: QubesVM) -> None:
        """Start a VM and wait for its session"""
        await vm.start()
        await qubes.tests.wait_for_session(vm, self.log)

    async def setup(self, skip_start: bool = False) -> None:
        """Create the disposable templates and start them once"""
        self.disp_base = self.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name=self.qubesd.make_vm_name("dvm"),
            label="red",
            template_for_dispvms=True,
        )
        await self.disp_base.create_on_disk()
        self.disp_base_alt = self.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name=self.qubesd.make_vm_name("dvm-alt"),
            label="red",
            template_for_dispvms=True,
        )
        await self.disp_base_alt.create_on_disk()
        if not skip_start:
            await asyncio.gather(
                self.start_vm(self.disp_base),
                self.start_vm(self.disp_base_alt),
            )
            await asyncio.gather(
                self.disp_base.shutdown(wait=True),
                self.disp_base_alt.shutdown(wait=True),
            )
        # Setting "default_dispvm" fires the preload event before patches of
        # each test function is applied.
        if "_preload_" not in self.test_name:
            self.app.default_dispvm = self.disp_base
        await self.cleanup_preload()
        self.app.save()
        self.preload_cmd = [
            "qvm-run",
            "-p",
            "--no-color-output",
            "--no-color-stderr",
            f"--dispvm={self.disp_base.name}",
            "--",
            "qubesdb-read /name | tr -d '\n'",
        ]
        self.log.info("end")

    async def teardown(self) -> None:
        """Remove the preloaded disposables and the test settings"""
        self.log.info("start")
        if "gui" in self.disp_base.features:
            del self.disp_base.features["gui"]
        await self.cleanup_preload()
        # See comment in setup().
        if "_preload_" not in self.test_name:
            self.app.default_dispvm = None
        self.app.save()
        self.log.info("end")

    async def _run_cmd_and_log_output(
        self,
        qube: QubesVM,
        cmd: str,
        user: str = "root",
        timeout: float = 30,
    ) -> None:
        """Run cmd in qube and log its output, even when the command fails."""
        try:
            stdout, _ = await asyncio.wait_for(
                qube.run_for_stdio(cmd, user=user, stderr=subprocess.STDOUT),
                timeout=timeout,
            )
        except subprocess.CalledProcessError as e:
            stdout = getattr(e, "stdout", str(e))
        self.log.critical("{}: {}: {}".format(qube.name, cmd, stdout))

    def _test_event_handler(
        self, vm, event, *args, **kwargs
    ):  # pylint: disable=unused-argument
        """Count one more occurrence of event for vm."""
        self.log.info("%s[%s]", vm.name, event)
        self.event_handler.setdefault(vm.name, {}).setdefault(event, 0)
        self.event_handler[vm.name][event] += 1

    def _test_event_handler_remove(self, vm, event):
        """Reset the count of event for vm to zero."""
        self.log.info("%s[%s]", vm.name, event)
        self.event_handler.setdefault(vm.name, {})[event] = 0

    def _test_event_was_handled(self, vm, event):
        """Return how many times event was seen for the qube named vm, or None
        if never.
        """
        return self.event_handler.get(vm, {}).get(event)

    _EVENTS = [
        # appvm
        "domain-preload-dispvm-start",
        "domain-preload-dispvm-used",
        # dispvm
        "domain-feature-set:preload-dispvm-in-progress",
        "domain-feature-delete:preload-dispvm-in-progress",
        "domain-feature-set:preload-dispvm-completed",
        "domain-paused",
        "domain-unpaused",
        "domain-feature-delete:internal",
        # debug
        "domain-shutdown",
        "domain-remove-from-disk",
        "domain-pre-delete",
        "domain-delete",
    ]

    def _register_handlers(self, vm: QubesVM) -> None:
        """Count the preload and lifecycle events of vm from now on."""
        for event in self._EVENTS:
            vm.add_handler(event, self._test_event_handler)
        self.handled_vms.append(vm)

    def unregister_handlers(self) -> None:
        """Remove the event handlers from the qubes. They would otherwise
        outlive the helpers when the qubes are removed."""
        for vm in self.handled_vms:
            for event in self._EVENTS:
                with suppress(KeyError):
                    vm.remove_handler(event, self._test_event_handler)
        self.handled_vms.clear()

    def on_domain_add(self, app: Qubes, event: str, vm: QubesVM) -> None:
        # pylint: disable=unused-argument
        """Count the events of each qube added to the app."""

        self._register_handlers(vm)

    async def cleanup_preload_run(self, qube, down_to=0):
        """Remove the preloaded disposables of qube past the first down_to, and
        wait until they are gone.
        """
        old_preload = qube.features.get("preload-dispvm", "")
        old_preload = old_preload.split(" ") if old_preload else []
        if not old_preload:
            return
        old_preload = old_preload[down_to:]
        self.log.info(
            "cleaning up preloaded disposables: %s:%s", qube.name, old_preload
        )
        tasks = [self.app.domains[x].cleanup() for x in old_preload]
        await asyncio.gather(*tasks)
        await self.wait_for_dispvm_destroy(old_preload)

    async def cleanup_preload(self) -> None:
        """Remove the preloaded disposables and the preload features of dom0 and
        the disposable templates.

        Other tests that preload on the whole system would otherwise see them.
        """
        self.log.info("start")
        default_dispvm = self.app.default_dispvm
        # Clean features from all qubes to avoid them being considered by
        # tests that target preloads on the whole system, such as
        # `/usr/lib/qubes/preload-dispvm`.
        if "preload-dispvm-threshold" in self.app.domains["dom0"].features:
            self.log.info("deleting global threshold feature")
            del self.app.domains["dom0"].features["preload-dispvm-threshold"]
        for qube in self.app.domains:
            if "preload-dispvm-max" not in qube.features or qube not in [
                self.app.domains["dom0"],
                default_dispvm,
                self.disp_base,
                self.disp_base_alt,
            ]:
                continue
            self.log.info(
                "removing preloaded disposables configured in: '%s'", qube.name
            )
            target = qube
            if qube.klass == "AdminVM" and default_dispvm:
                target = default_dispvm
            old_preload_max = qube.features.get("preload-dispvm-max") or 0
            await self.wait_preload(
                old_preload_max, fail_on_timeout=False, timeout=20
            )
            await self.cleanup_preload_run(target)
            self.log.info("deleting max preload feature")
            del qube.features["preload-dispvm-max"]
        self.log.info("end")

    async def no_preload(self):
        """Set the preload maximum of the disposable template to zero.

        It is a coroutine so it can be gathered with a disposable request.
        """
        # Trick to gather this function as an async task.
        await asyncio.sleep(0)
        self.disp_base.features["preload-dispvm-max"] = False

    def log_preload(self):
        """Log the global and per-template preload maximum and the preloaded
        disposables.
        """
        preload_dict = {}
        default_dispvm = self.app.default_dispvm
        global_preload_max = None
        if default_dispvm:
            global_preload_max = default_dispvm.get_feat_global_preload_max()
        threshold = self.adminvm.features.get("preload-dispvm-threshold", None)
        preload_dict["global"] = {
            "name": default_dispvm.name if default_dispvm else None,
            "max": global_preload_max,
            "threshold": threshold,
        }
        for qube in [self.disp_base, self.disp_base_alt]:
            preload = qube.get_feat_preload()
            preload_max = qube.get_feat_preload_max()
            preload_dict[qube.name] = {"max": preload_max, "list": preload}
        self.log.info(preload_dict)

    async def wait_preload(
        self,
        preload_max,
        appvm=None,
        wait_completion=True,
        fail_on_timeout=True,
        timeout=0,
    ):
        """Waiting for completion avoids coroutine objects leaking."""
        self.log.info("start")
        if not appvm:
            appvm = self.disp_base
        if not timeout:
            timeout = appvm.qrexec_timeout
        for _ in range(timeout):
            preload_dispvm = appvm.get_feat_preload()
            if len(preload_dispvm) == preload_max:
                break
            await asyncio.sleep(1)
        else:
            if fail_on_timeout:
                pytest.fail("didn't preload in time")
        if not wait_completion:
            self.log.info("end")
            return
        preload_dispvm = appvm.get_feat_preload()
        preload_unfinished = preload_dispvm
        for _ in range(timeout):
            for qube in preload_unfinished.copy():
                if qube not in self.app.domains:
                    break
                if self.app.domains[qube].preload_complete.is_set():
                    self.log.info("preload completed for '%s'", qube)
                    preload_unfinished.remove(qube)
                    continue
            if not preload_unfinished:
                break
            await asyncio.sleep(1)
        else:
            if fail_on_timeout:
                pytest.fail("last preloaded didn't complete in time")
        self.log.info("end")

    async def wait_for_dispvm_destroy(
        self, dispvm_names: Iterable[str]
    ) -> None:
        """Wait up to 20 seconds until no qube with one of dispvm_names exists,
        and fail otherwise.
        """
        self.log.info("start")
        timeout = 20
        while True:
            if set(dispvm_names).isdisjoint(self.app.domains):
                break
            await asyncio.sleep(1)
            timeout -= 1
            if timeout <= 0:
                pytest.fail("didn't destroy dispvm(s) in time")
        self.log.info("end")

    async def run_preload_proc(self, timeout=60):
        """Run the preload command in dom0 and return its stdout."""
        self.log.info("start")
        proc = await asyncio.create_subprocess_exec(
            *self.preload_cmd,
            stdout=asyncio.subprocess.PIPE,
            stdin=asyncio.subprocess.DEVNULL,
        )
        try:
            stdout, _ = await asyncio.wait_for(
                proc.communicate(), timeout=timeout
            )
            return stdout.decode()
        except asyncio.TimeoutError:
            proc.terminate()
            await proc.wait()
            raise
        finally:
            self.log.info("end")

    async def run_preload(
        self, subtests: "pytest.Subtests", assert_stdout: bool = True
    ) -> None:
        """Use the first preloaded disposable and check that it ran the command,
        sent the expected events and was replaced.
        """
        self.log.info("start")
        appvm = self.disp_base
        dispvm = appvm.get_feat_preload()[0]
        dispvm = self.app.domains[dispvm]
        assert dispvm.is_preload
        assert dispvm.features.get("internal", False)
        dispvm_name = dispvm.name
        self._test_event_handler_remove(appvm, "domain-preload-dispvm-start")
        self._test_event_handler_remove(dispvm, "domain-unpaused")

        stdout = await self.run_preload_proc(timeout=appvm.qrexec_timeout)
        if assert_stdout:
            assert stdout == dispvm_name
        test_cases = [
            (False, appvm.name, "domain-preload-dispvm-start", True),
            (True, appvm.name, "domain-preload-dispvm-used", True),
            (
                True,
                dispvm_name,
                "domain-feature-set:preload-dispvm-in-progress",
                True,
            ),
            (
                True,
                dispvm_name,
                "domain-feature-delete:preload-dispvm-in-progress",
                True,
            ),
            (
                True,
                dispvm_name,
                "domain-feature-set:preload-dispvm-completed",
                True,
            ),
            (
                True,
                dispvm_name,
                "domain-unpaused",
                self._test_event_was_handled(dispvm_name, "domain-paused"),
            ),
            (
                True,
                dispvm_name,
                "domain-feature-delete:internal",
                not appvm.features.get("internal", False),
            ),
        ]
        for assert_type, qube, event, test in test_cases:
            with subtests.test(
                assert_type=assert_type, qube=qube, event=event, test=test
            ):
                if test:
                    event_result = self._test_event_was_handled(qube, event)
                    if assert_type:
                        assert event_result
                    else:
                        assert not event_result
        delay = appvm.get_feat_preload_delay()
        await asyncio.sleep(abs(delay))
        next_preload_list = appvm.get_feat_preload()
        assert next_preload_list
        assert dispvm_name not in next_preload_list
        self.log.info("end")


def _defer_tpl_case(dvm: DispVMHelpers) -> DeferTplCase:
    """Return the test case for defer_tpl() of the DispVM helpers"""
    return DeferTplCase(dvm.app, dvm.log, dvm.qubesd.make_vm_name, dvm.start_vm)


@contextlib.asynccontextmanager
async def dispvm_helpers(
    qubesd: PrivateQubesd,
    request: pytest.FixtureRequest,
    template: str | None = None,
    skip_start: bool = False,
) -> AsyncIterator[DispVMHelpers]:
    """DispVMHelpers set up for the test, on the private qubesd"""
    helpers = DispVMHelpers(qubesd, request.node.originalname)
    formatters = [(h, h.formatter) for h in logging.root.handlers]
    for handler, _ in formatters:
        handler.setFormatter(Formatter(debug=True))
    qubesd.app.add_handler("domain-add", helpers.on_domain_add)
    try:
        qubesd.init_default_template(template)
        await helpers.setup(skip_start=skip_start)
        yield helpers
        await helpers.teardown()
    finally:
        qubesd.app.remove_handler("domain-add", helpers.on_domain_add)
        helpers.unregister_handlers()
        for handler, formatter in formatters:
            handler.setFormatter(formatter)
        helpers.__dict__.clear()


@pytest_asyncio.fixture(loop_scope="session")
async def dvm(
    private_qubesd: PrivateQubesd,
    request: pytest.FixtureRequest,
) -> AsyncIterator[DispVMHelpers]:
    """Private qubesd: DispVMHelpers, disposable templates started once"""
    template = None
    if "template" in request.fixturenames:
        template = request.getfixturevalue("template")
        skip_whonix_gw(template)
    async with dispvm_helpers(private_qubesd, request, template) as helpers:
        yield helpers


@pytest_asyncio.fixture(loop_scope="session")
async def dvm_not_started(
    private_qubesd: PrivateQubesd,
    request: pytest.FixtureRequest,
) -> AsyncIterator[DispVMHelpers]:
    """Private qubesd: DispVMHelpers, disposable templates never started"""
    async with dispvm_helpers(
        private_qubesd, request, skip_start=True
    ) as helpers:
        yield helpers


class TC_10_DispVM_Misc:
    """
    Tests that are not preloaded disposable specific, or template specific.
    """

    __test__ = True

    @staticmethod
    async def gen_named(dvm: DispVMHelpers) -> DispVM:
        dispvm = dvm.app.add_new_vm(
            qubes.vm.dispvm.DispVM,
            template=dvm.disp_base,
            auto_cleanup=False,
            name=dvm.qubesd.make_vm_name("named-disp"),
        )
        await dispvm.create_on_disk()
        return dispvm

    @staticmethod
    async def gen_unnamed(dvm: DispVMHelpers) -> DispVM:
        dispvm = await qubes.vm.dispvm.DispVM.from_appvm(dvm.disp_base)
        assert dispvm is not None
        return dispvm

    async def gen_disp(self, dvm: DispVMHelpers, named: bool) -> DispVM:
        if named:
            return await self.gen_named(dvm)
        return await self.gen_unnamed(dvm)

    @staticmethod
    @contextlib.asynccontextmanager
    async def _test_cleanup(
        dvm: DispVMHelpers,
        dispvm: qubes.vm.dispvm.DispVM,
        removed: bool,
        early_cleanup: bool,
        skip_cleanup: bool = False,
    ) -> AsyncIterator[None]:
        # pylint: disable=protected-access
        name = dispvm.name
        try:
            yield
        finally:
            if not skip_cleanup and early_cleanup:
                await dispvm.cleanup()
            if removed:
                dvm._test_event_was_handled(dispvm, "domain-shutdown")
                assert name not in dvm.app.domains
            else:
                assert name in dvm.app.domains
            if not skip_cleanup and not early_cleanup:
                await dispvm.cleanup()

    async def _test_cleanup_not_running(
        self, dvm: DispVMHelpers, named: bool
    ) -> None:
        dvm.log.info("cleanup while not running")
        dispvm = await self.gen_disp(dvm, named=named)
        async with self._test_cleanup(
            dvm,
            dispvm=dispvm,
            removed=True,
            early_cleanup=True,
        ):
            pass

    async def _test_cleanup_running(
        self, dvm: DispVMHelpers, named: bool
    ) -> None:
        dvm.log.info("cleanup while running")
        dispvm = await self.gen_disp(dvm, named=named)
        async with self._test_cleanup(
            dvm, dispvm=dispvm, removed=True, early_cleanup=True
        ):
            await dispvm.start()

    async def _test_cleanup_on_shutdown(
        self, dvm: DispVMHelpers, named: bool
    ) -> None:
        dvm.log.info("cleanup while running triggered by shutdown")
        dispvm = await self.gen_disp(dvm, named=named)
        async with self._test_cleanup(
            dvm,
            dispvm=dispvm,
            removed=dispvm.auto_cleanup,
            early_cleanup=False,
            skip_cleanup=dispvm.auto_cleanup,
        ):
            await dispvm.start()
            await dispvm.kill()

    async def _test_cleanup_failed_start(
        self, dvm: DispVMHelpers, named: bool
    ) -> None:
        dvm.log.info("insufficient memory reserve (early startup failure)")
        dispvm = await self.gen_disp(dvm, named=named)
        unpatched_open = open

        def mock_open_mem_raise(file, *args, **kwargs):
            if file == qubes.config.qmemman_avail_mem_file:
                raise FileNotFoundError(2, "No such file or directory", file)
            return unpatched_open(file, *args, **kwargs)

        dispvm.memory = dvm.app.host.memory_total * 2
        with patch("builtins.open", side_effect=mock_open_mem_raise):
            async with self._test_cleanup(
                dvm,
                dispvm=dispvm,
                removed=dispvm.auto_cleanup,
                early_cleanup=False,
                skip_cleanup=dispvm.auto_cleanup,
            ):
                with contextlib.suppress(qubes.exc.QubesMemoryError):
                    await dispvm.start()
                dvm.log.info("post start")

    async def _test_cleanup_cancel_start(
        self, dvm: DispVMHelpers, named: bool
    ) -> None:
        dvm.log.info(
            "cancel startup by killing domain before domain is started"
        )
        dispvm = await self.gen_disp(dvm, named=named)

        async def _kill_on_pre_spawn(*_args, **_kwargs):
            dispvm.log.info("domain-pre-spawn awaiting kill()")
            await dispvm.kill()
            dispvm.log.info("domain-pre-spawn completed kill()")

        dispvm.add_handler("domain-pre-spawn", _kill_on_pre_spawn)
        async with self._test_cleanup(
            dvm,
            dispvm=dispvm,
            removed=dispvm.auto_cleanup,
            early_cleanup=False,
            skip_cleanup=dispvm.auto_cleanup,
        ):
            with contextlib.suppress(asyncio.CancelledError):
                await dispvm.start()
            dvm.log.info("post start")

    async def test_000_named_disp_shutdown(
        self, dvm_not_started: DispVMHelpers, subtests: "pytest.Subtests"
    ) -> None:
        """Test shutdown of named disposable."""
        dvm = dvm_not_started
        dvm.log.info("start")
        named = True
        with subtests.test(msg="Cleanup if not running"):
            await self._test_cleanup_not_running(dvm, named=named)
        with subtests.test(msg="Cleanup if running"):
            await self._test_cleanup_running(dvm, named=named)
        with subtests.test(msg="Do not cleanup if exception raised on startup"):
            await self._test_cleanup_failed_start(dvm, named=named)
        with subtests.test(msg="Do not cleanup if killing on startup"):
            await self._test_cleanup_cancel_start(dvm, named=named)
        with subtests.test(msg="Do not cleanup if shutting down"):
            await self._test_cleanup_on_shutdown(dvm, named=named)
        dvm.log.info("end")

    async def test_001_unnamed_disp_shutdown(
        self, dvm_not_started: DispVMHelpers, subtests: "pytest.Subtests"
    ) -> None:
        """Test shutdown of unnamed disposable."""
        dvm = dvm_not_started
        dvm.log.info("start")
        named = False
        with subtests.test(msg="Cleanup if not running"):
            await self._test_cleanup_not_running(dvm, named=named)
        with subtests.test(msg="Cleanup if running"):
            await self._test_cleanup_running(dvm, named=named)
        with subtests.test(msg="Cleanup failed startup: exception raise"):
            await self._test_cleanup_failed_start(dvm, named=named)
        with subtests.test(msg="Cleanup failed startup: kill requested"):
            await self._test_cleanup_cancel_start(dvm, named=named)
        with subtests.test(msg="Cleanup if shutting down"):
            await self._test_cleanup_on_shutdown(dvm, named=named)
        dvm.log.info("end")


class TC_21_DispVM_Preload:
    """
    Template-independent DisposableVM preload tests.

    These tests do not depend on the template OS and previously ran once
    per template (Debian/Fedora/Whonix), unnecessarily slowing down the
    integration test suite. They execute only once on the default template.
    """

    __test__ = True

    # pylint: disable=protected-access

    async def test_000_defer_tpl_of_disp_tpl(self, dvm: DispVMHelpers) -> None:
        """Test deferred template of disposable template."""
        await defer_tpl(test_case=_defer_tpl_case(dvm), qube=dvm.disp_base)

    async def test_001_defer_tpl_of_disp_tpl_with_running_disp(
        self, dvm: DispVMHelpers
    ) -> None:
        """Test deferred template of disposable template while there are
        disposables running."""
        dispvm = dvm.app.add_new_vm(
            qubes.vm.dispvm.DispVM,
            template=dvm.disp_base,
            auto_cleanup=False,
            name=dvm.qubesd.make_vm_name("named-disp"),
        )
        halted_dispvm = dvm.app.add_new_vm(
            qubes.vm.dispvm.DispVM,
            template=dvm.disp_base,
            auto_cleanup=False,
            name=dvm.qubesd.make_vm_name("named-disp-halted"),
        )
        assert isinstance(dispvm, qubes.vm.dispvm.DispVM)
        assert isinstance(halted_dispvm, qubes.vm.dispvm.DispVM)
        await dispvm.create_on_disk()
        await halted_dispvm.create_on_disk()
        await dispvm.start()
        await defer_tpl(test_case=_defer_tpl_case(dvm), qube=dvm.disp_base)

    async def test_002_defer_tpl_of_disp(self, dvm: DispVMHelpers) -> None:
        """Test deferred template of disposable."""
        dispvm = dvm.app.add_new_vm(
            qubes.vm.dispvm.DispVM,
            template=dvm.disp_base,
            auto_cleanup=False,
            name=dvm.qubesd.make_vm_name("named-disp"),
        )
        assert isinstance(dispvm, qubes.vm.dispvm.DispVM)
        await dispvm.create_on_disk()
        await defer_tpl(test_case=_defer_tpl_case(dvm), qube=dispvm)

    async def test_002_defer_tpl_of_unnamed_disp(
        self, dvm: DispVMHelpers
    ) -> None:
        """Test deferred template of unnamed disposable."""
        dispvm = await qubes.vm.dispvm.DispVM.from_appvm(dvm.disp_base)
        assert isinstance(dispvm, qubes.vm.dispvm.DispVM)
        assert dispvm.auto_cleanup
        dispvm.template = dvm.disp_base_alt
        await dispvm.start()
        with pytest.raises(qubes.exc.QubesVMNotHaltedError):
            dispvm.template = dvm.disp_base

    async def test_003_defer_tpl_of_disp_with_standalone_template(
        self, dvm: DispVMHelpers
    ) -> None:
        """Test deferred template of disposable with standalone as template."""
        standalone_disposable_template = dvm.app.add_new_vm(
            qubes.vm.standalonevm.StandaloneVM,
            name=dvm.qubesd.make_vm_name("std-dvm"),
            label="red",
            template_for_dispvms=True,
        )
        await standalone_disposable_template.create_on_disk()
        dispvm = dvm.app.add_new_vm(
            qubes.vm.dispvm.DispVM,
            template=dvm.disp_base,
            auto_cleanup=False,
            name=dvm.qubesd.make_vm_name("named-disp"),
        )
        assert isinstance(dispvm, qubes.vm.dispvm.DispVM)
        await dispvm.create_on_disk()
        await defer_tpl(test_case=_defer_tpl_case(dvm), qube=dispvm)

    async def test_004_defer_tpl_of_disp_with_std_tpl_and_running_disp(
        self, dvm: DispVMHelpers
    ) -> None:
        """Test deferred template of disposable with standalone as template
        and a running disposable."""
        standalone_disposable_template = dvm.app.add_new_vm(
            qubes.vm.standalonevm.StandaloneVM,
            name=dvm.qubesd.make_vm_name("std-dvm"),
            label="red",
            template_for_dispvms=True,
        )
        await standalone_disposable_template.create_on_disk()
        dispvm = dvm.app.add_new_vm(
            qubes.vm.dispvm.DispVM,
            template=dvm.disp_base,
            auto_cleanup=False,
            name=dvm.qubesd.make_vm_name("named-disp"),
        )
        halted_dispvm = dvm.app.add_new_vm(
            qubes.vm.dispvm.DispVM,
            template=dvm.disp_base,
            auto_cleanup=False,
            name=dvm.qubesd.make_vm_name("named-disp-halted"),
        )
        assert isinstance(dispvm, qubes.vm.dispvm.DispVM)
        assert isinstance(halted_dispvm, qubes.vm.dispvm.DispVM)
        await dispvm.create_on_disk()
        await dispvm.start()
        await halted_dispvm.create_on_disk()
        await defer_tpl(test_case=_defer_tpl_case(dvm), qube=dvm.disp_base)

    async def test_011_preload_reject_max(self, dvm: DispVMHelpers) -> None:
        """Test preloading when max has been reached"""
        await qubes.vm.dispvm.DispVM.from_appvm(dvm.disp_base, preload=True)
        assert 0 == len(dvm.disp_base.get_feat_preload())

    async def test_012_preload_low_mem(self, dvm: DispVMHelpers) -> None:
        """Test preloading with low memory"""
        # pylint: disable=unspecified-encoding
        dvm.log.info("start")
        unpatched_open = open
        memory = int(getattr(dvm.disp_base, "memory", 0) * 1024**2)

        def mock_open_mem(
            file: "_typeshed.FileDescriptorOrPath",
            *args: Any,
            **kwargs: Any,
        ) -> IO[Any]:
            if file == qubes.config.qmemman_avail_mem_file:
                return mock_open(read_data=str(memory))()
            return unpatched_open(file, *args, **kwargs)

        def mock_open_mem_threshold(
            file: "_typeshed.FileDescriptorOrPath",
            *args: Any,
            **kwargs: Any,
        ) -> IO[Any]:
            if file == qubes.config.qmemman_avail_mem_file:
                return mock_open(read_data=str(memory * 2))()
            return unpatched_open(file, *args, **kwargs)

        preload_max = 2
        with patch("builtins.open", side_effect=mock_open_mem):
            dvm.log.info("low mem standard")
            dvm.disp_base.features["preload-dispvm-max"] = str(preload_max)
            await dvm.wait_preload(
                preload_max, fail_on_timeout=False, timeout=15
            )
            assert 1 == len(dvm.disp_base.get_feat_preload())
            # Nothing will be done here, just to prepare to the next test.
            dvm.disp_base.features["preload-dispvm-max"] = str(preload_max - 1)

        with patch("builtins.open", side_effect=mock_open_mem_threshold):
            dvm.log.info("low mem threshold")
            dvm.adminvm.features["preload-dispvm-threshold"] = memory
            dvm.disp_base.features["preload-dispvm-max"] = str(preload_max)
            await dvm.wait_preload(
                preload_max, fail_on_timeout=False, timeout=15
            )
            assert 1 == len(dvm.disp_base.get_feat_preload())

    async def test_012_preload_low_mem_early_startup(
        self, dvm: DispVMHelpers
    ) -> None:
        """Test preloading with low memory on early startup"""
        # pylint: disable=unspecified-encoding
        dvm.log.info("start")
        unpatched_open = open

        def mock_open_mem_raise(
            file: "_typeshed.FileDescriptorOrPath",
            *args: Any,
            **kwargs: Any,
        ) -> IO[Any]:
            if file == qubes.config.qmemman_avail_mem_file:
                raise FileNotFoundError(2, "No such file or directory", file)
            return unpatched_open(file, *args, **kwargs)

        preload_max = 2
        with patch("builtins.open", side_effect=mock_open_mem_raise):
            dvm.log.info("insufficient memory reserve (early startup failure)")
            old_memory = dvm.disp_base.memory
            old_dispvms = [
                qube.name
                for qube in dvm.app.domains
                if getattr(qube, "is_preload", False)
            ]
            dvm.disp_base.memory = dvm.app.host.memory_total * 2
            dvm.disp_base.features["preload-dispvm-max"] = str(preload_max)
            await dvm.wait_preload(
                preload_max, fail_on_timeout=False, timeout=15
            )
            assert 0 == len(dvm.disp_base.get_feat_preload())
            new_dispvms = [
                qube.name
                for qube in dvm.app.domains
                if getattr(qube, "is_preload", False)
            ]
            assert new_dispvms == old_dispvms

        # Nothing will be done here, just to prepare to the next test.
        dvm.disp_base.features["preload-dispvm-max"] = "0"
        with patch("builtins.open", side_effect=mock_open_mem_raise):
            dvm.log.info("enough memory reserve but no avail-mem file")
            dvm.disp_base.memory = old_memory
            dvm.disp_base.features["preload-dispvm-max"] = str(preload_max)
            await dvm.wait_preload(preload_max)
            assert 2 == len(dvm.disp_base.get_feat_preload())

        dvm.log.info("end")

    async def test_015_preload_race_more(self, dvm: DispVMHelpers) -> None:
        """Test race requesting multiple preloaded qubes"""
        dvm.log.info("start")
        preload_max = 3
        dvm.disp_base.features["preload-dispvm-max"] = str(preload_max)
        await dvm.wait_preload(preload_max)
        old_preload = dvm.disp_base.get_feat_preload()
        tasks = [
            dvm.run_preload_proc(timeout=dvm.disp_base.qrexec_timeout)
            for _ in range(preload_max)
        ]
        targets = await asyncio.gather(*tasks)
        await dvm.wait_preload(preload_max)
        preload_dispvm = dvm.disp_base.get_feat_preload()
        assert set(old_preload).isdisjoint(preload_dispvm)
        assert len(targets) == preload_max
        assert len(targets) == len(set(targets))
        dvm.log.info("end")

    async def test_016_preload_race_less(self, dvm: DispVMHelpers) -> None:
        """Test race requesting preloaded qube while the maximum is zeroed."""
        dvm.log.info("start")
        preload_max = 1
        dvm.disp_base.features["preload-dispvm-max"] = str(preload_max)
        await dvm.wait_preload(preload_max, wait_completion=False)
        tasks = [
            dvm.run_preload_proc(timeout=dvm.disp_base.qrexec_timeout),
            dvm.no_preload(),
        ]
        target = await asyncio.gather(*tasks)
        target_dispvm = target[0]
        assert target_dispvm.startswith("disp")
        dvm.log.info("end")

    async def test_017_preload_autostart(self, dvm: DispVMHelpers) -> None:
        """The script triggers the API call 'admin.vm.CreateDisposable+preload'
        which is responsible for bootstrapping."""
        dvm.log.info("start")
        dvm.app.default_dispvm = dvm.disp_base

        dvm.log.info("must not change as max is 0")
        proc = await asyncio.create_subprocess_exec(
            "/usr/lib/qubes/preload-dispvm"
        )
        await asyncio.wait_for(proc.communicate(), timeout=10)
        assert dvm.disp_base.get_feat_preload() == []

        preload_max = 1
        dvm.log.info("must not change existing preloaded disposables")
        dvm.disp_base.features["preload-dispvm-max"] = str(preload_max)
        await dvm.wait_preload(preload_max)
        old_preload = dvm.disp_base.get_feat_preload()
        proc = await asyncio.create_subprocess_exec(
            "/usr/lib/qubes/preload-dispvm"
        )
        await asyncio.wait_for(proc.wait(), timeout=10)
        preload_dispvm = dvm.disp_base.get_feat_preload()
        assert (
            old_preload == preload_dispvm
        ), f"old_preload={old_preload} preload_dispvm={preload_dispvm}"

        preload_max += 1
        dvm.log.info("global refill must work")
        dvm.adminvm.features["preload-dispvm-max"] = str(preload_max)
        await dvm.wait_preload(preload_max)
        old_old_preload = dvm.disp_base.get_feat_preload()
        await dvm.cleanup_preload_run(dvm.disp_base, down_to=preload_max - 1)
        old_preload = dvm.disp_base.get_feat_preload()
        assert len(old_preload) == preload_max - 1
        assert old_preload[0] in old_old_preload
        proc = await asyncio.create_subprocess_exec(
            "/usr/lib/qubes/preload-dispvm"
        )
        try:
            await asyncio.wait_for(proc.wait(), timeout=40)
        except asyncio.TimeoutError:
            debug_preload = dvm.disp_base.get_feat_preload()
            for qube in debug_preload:
                qube = dvm.app.domains[qube]
                if qube.is_paused():
                    await asyncio.wait_for(qube.unpause(), timeout=5)
                await dvm._run_cmd_and_log_output(
                    qube, "systemtl --user is-system-running", user="user"
                )
                await dvm._run_cmd_and_log_output(
                    qube, "systemtl is-system-running", user="root"
                )
                await dvm._run_cmd_and_log_output(
                    qube, "systemd-analyze --no-pager --user blame", user="user"
                )
                await dvm._run_cmd_and_log_output(
                    qube, "systemd-analyze --no-pager blame", user="root"
                )
                await dvm._run_cmd_and_log_output(
                    qube, "journalctl --no-pager --user", user="user"
                )
                await dvm._run_cmd_and_log_output(
                    qube, "journalctl --no-pager", user="root"
                )
            raise
        preload_dispvm = dvm.disp_base.get_feat_preload()
        assert old_preload[0] in preload_dispvm
        assert len(preload_dispvm) == preload_max

        dvm.app.default_dispvm = None
        dvm.log.info("end")

    async def test_018_preload_global(self, dvm: DispVMHelpers) -> None:
        """Tweak global preload setting and global dispvm."""
        dvm.log.info("start")
        dvm.log_preload()
        preload_max = 1

        dvm.log.info("set global dispvm")
        dvm.app.default_dispvm = dvm.disp_base
        dvm.log.info("set global feat, state must change")
        dvm.adminvm.features["preload-dispvm-max"] = str(preload_max)
        await dvm.wait_preload(preload_max)

        dvm.log_preload()
        dvm.log.info("set local feat, state must not change")
        preload_max += 1
        dvm.disp_base.features["preload-dispvm-max"] = str(preload_max)
        await dvm.wait_preload(preload_max, fail_on_timeout=False, timeout=15)
        assert len(dvm.disp_base.get_feat_preload()) == 1

        dvm.log_preload()
        dvm.log.info("del local feat, state must not change")
        del dvm.disp_base.features["preload-dispvm-max"]
        await asyncio.sleep(5)
        assert len(dvm.disp_base.get_feat_preload()) == 1

        dvm.log_preload()
        dvm.log.info("set local feat and del global feat, state must change")
        dvm.disp_base.features["preload-dispvm-max"] = str(preload_max)
        del dvm.adminvm.features["preload-dispvm-max"]
        await dvm.wait_preload(preload_max)

        dvm.log_preload()
        dvm.log.info("del local feat and set global feat, state must change")
        preload_max -= 1
        preload_remove = dvm.app.default_dispvm.get_feat_preload()
        dvm.disp_base.features["preload-dispvm-max"] = ""
        await dvm.wait_for_dispvm_destroy(preload_remove)
        dvm.adminvm.features["preload-dispvm-max"] = str(preload_max)
        await dvm.wait_preload(preload_max)
        assert len(dvm.disp_base.get_feat_preload()) == preload_max

        dvm.log_preload()
        dvm.log.info("switch global dispvm, state must change")
        dvm.app.default_dispvm = dvm.disp_base_alt
        await dvm.wait_preload(preload_max, appvm=dvm.disp_base_alt)

        dvm.log_preload()
        dvm.log.info("set local feat, state must not change")
        preload_max += 1
        dvm.disp_base.features["preload-dispvm-max"] = str(preload_max)
        await dvm.wait_preload(preload_max)

        dvm.log_preload()
        dvm.log.info("switch back global dispvm, state must change")
        preload_remove = dvm.app.default_dispvm.get_feat_preload()
        dvm.app.default_dispvm = dvm.disp_base
        await dvm.wait_for_dispvm_destroy(preload_remove)
        await dvm.wait_preload(preload_max)

        dvm.log_preload()
        dvm.log.info("unset global dispvm, state must change")
        preload_remove = dvm.app.default_dispvm.get_feat_preload()
        dvm.app.default_dispvm = None
        await dvm.wait_for_dispvm_destroy(preload_remove)

        dvm.log_preload()
        dvm.log.info("end")

    async def test_019_preload_discard_outdated_volumes(
        self, dvm: DispVMHelpers
    ) -> None:
        """Discard preload if volumes are outdated compared to its templates."""
        dvm.log.info("start")
        dvm.log_preload()
        preload_max = 1

        dvm.disp_base.features["preload-dispvm-max"] = str(preload_max)
        for qube in [dvm.disp_base, dvm.disp_base.template]:
            dvm.log.info(
                "discard because of outdated volume originating from %s",
                qube.name,
            )
            await dvm.wait_preload(preload_max)
            old_preload = dvm.disp_base.get_feat_preload()
            await qube.start()
            # If services are still starting, it may delay shutdown longer than
            # the default timeout. Because we can't just kill default
            # templates, wait gracefully for system services to have started.
            await qube.run_service_for_stdio("qubes.WaitForRunningSystem")
            dvm.log.info("shutdown '%s'", qube.name)
            await qube.shutdown(wait=True)
            await dvm.wait_preload(preload_max)
            preload_dispvm = dvm.disp_base.get_feat_preload()
            assert set(old_preload).isdisjoint(
                preload_dispvm
            ), f"old_preload={old_preload} preload_dispvm={preload_dispvm}"

        dvm.log_preload()
        dvm.log.info("end")

    async def test_020_preload_discard_outdated_volume_size(
        self, dvm: DispVMHelpers
    ) -> None:
        """Discard preload if private size differs with disposable template."""
        dvm.log.info("start")
        dvm.log_preload()
        preload_max = 1
        dvm.disp_base.features["preload-dispvm-max"] = str(preload_max)
        await dvm.wait_preload(preload_max)
        preload_dispvm = dvm.disp_base.get_feat_preload()
        old_size = dvm.disp_base.volume_config["private"]["size"]
        size = int(old_size) + 512
        await dvm.disp_base.storage.resize("private", size)
        dvm.app.save()
        dispvm = await asyncio.wait_for(
            qubes.vm.dispvm.DispVM.from_appvm(dvm.disp_base), 30
        )
        assert dispvm is not None
        assert dispvm.name not in preload_dispvm
        await dispvm.cleanup()
        dvm.log.info("end")

    async def test_021_preload_discard_outdated_setting(
        self, dvm: DispVMHelpers
    ) -> None:
        """Discard preload if properties differ with the disposable template."""
        dvm.log.info("start")
        dvm.log_preload()
        preload_max = 1
        dvm.disp_base.features["preload-dispvm-max"] = str(preload_max)
        await dvm.wait_preload(preload_max)
        preload_dispvm = dvm.disp_base.get_feat_preload()
        dvm.disp_base.netvm = None
        dispvm = await asyncio.wait_for(
            qubes.vm.dispvm.DispVM.from_appvm(dvm.disp_base), 30
        )
        assert dispvm is not None
        assert dispvm.name not in preload_dispvm
        await dispvm.cleanup()
        await dvm.wait_preload(preload_max)
        dvm.log.info("end")


@pytest_asyncio.fixture(loop_scope="session")
async def disp_base(make_vm: "MakeVM", template: str) -> "AsyncVM":
    """System qubesd: a disposable template of the template, started once"""
    skip_whonix_gw(template)
    dvm = await make_vm("dvm", template=template, template_for_dispvms=True)
    await dvm.start()
    await qubes.tests.wait_for_session(dvm)
    await dvm.shutdown(wait=True)
    return dvm


class TC_20_DispVM:
    """Tests of disposables of the template under test, on the system qubesd."""

    __test__ = True

    # pylint: disable=unused-argument

    async def test_010_dvm_run_simple(
        self,
        admin_app: "AsyncQubes",
        disp_base: "AsyncVM",
    ) -> None:
        """Test that a disposable starts and runs a shell command."""
        dispvm = admin_app.new_disposable(disp_base)
        try:
            await dispvm.start()
            stdout, _ = await dispvm.run_service_for_stdio(
                "qubes.VMShell", input=b"echo test"
            )
            assert stdout == b"test\n"
        finally:
            await dispvm.cleanup()

    async def test_013_preload_gui(
        self, dvm: DispVMHelpers, template: str, subtests: "pytest.Subtests"
    ) -> None:
        """Test preloading with GUI feature enabled and use after
        completion."""
        dvm.log.info("start")
        preload_max = 1
        dvm.disp_base.features["gui"] = True
        dvm.disp_base.features["preload-dispvm-max"] = str(preload_max)
        await dvm.wait_preload(preload_max)
        dvm.preload_cmd.insert(1, "--service")
        dvm.preload_cmd[-1] = "qubes.WaitForSession"
        await dvm.run_preload(subtests, assert_stdout=False)
        dvm.log.info("end")

    async def test_014_preload_nogui(
        self, dvm: DispVMHelpers, template: str, subtests: "pytest.Subtests"
    ) -> None:
        """Test preloading with GUI feature disabled and use before
        completion."""
        dvm.log.info("start")
        preload_max = 1
        dvm.disp_base.features["gui"] = False
        dvm.disp_base.features["preload-dispvm-max"] = str(preload_max)
        await dvm.wait_preload(preload_max, wait_completion=False)
        dvm.preload_cmd.insert(1, "--no-gui")
        dvm.preload_cmd.insert(1, "--service")
        dvm.preload_cmd[-1] = "qubes.WaitForRunningSystem"
        await dvm.run_preload(subtests, assert_stdout=False)
        dvm.log.info("end")

    @staticmethod
    async def _check_ephemeral_storage(
        dispvm: "AsyncVM",
    ) -> None:
        """Check that the private volume of dispvm is read-only and its changes
        go to an ephemeral volume.
        """
        for name in ("root", "private"):
            assert not dispvm.volumes[name].rw, name
        assert dispvm.volumes["volatile"].ephemeral
        changes = dispvm.volumes["private-changes"]
        assert changes.rw
        assert changes.ephemeral
        run = run_for_output
        assert await run(dispvm, "qubesdb-read /qubes-ephemeral-storage") == "1"
        assert await run(dispvm, "cat /sys/block/xvdb/ro") == "1"
        assert (
            await run(
                dispvm,
                "if dd if=/dev/xvdb of=/dev/xvdb bs=4096 count=1 "
                "conv=notrunc oflag=direct 2>/dev/null; "
                "then echo written; else echo refused; fi",
            )
            == "refused"
        )
        assert (
            int(await run(dispvm, "cat /sys/block/xvde/size")) * 512
            == changes.size
        )
        slaves = await run(
            dispvm,
            "ls /sys/block/$(basename $(readlink -f "
            "/dev/mapper/snapshot-private))/slaves",
        )
        assert slaves.split() == ["xvdb", "xvde"]
        assert (
            await run(dispvm, "findmnt -n -o SOURCE /rw")
            == "/dev/mapper/snapshot-private"
        )
        assert (
            await run(dispvm, "cat /home/user/dvm-file", user="user")
            == "from dvm"
        )
        assert (
            await run(
                dispvm,
                "echo from disp > /home/user/disp-file && "
                "cat /home/user/disp-file",
                user="user",
            )
            == "from disp"
        )

    async def test_020_ephemeral_storage(
        self,
        admin_app: "AsyncQubes",
        make_vm: "MakeVM",
        disp_base: "AsyncVM",
        subtests: "pytest.Subtests",
    ) -> None:
        """Private changes go to an ephemeral volume, xvdb stays read-only"""
        if not disp_base.features.check_with_template(
            "supported-feature.ephemeral-storage", False
        ):
            pytest.skip("template does not support ephemeral-storage")
        await disp_base.start()
        await run_for_output(
            disp_base, "echo from dvm > /home/user/dvm-file", user="user"
        )
        await disp_base.shutdown(wait=True)
        disp_base.features["ephemeral-storage"] = True
        assert disp_base.volumes["private"].rw

        with subtests.test(msg="dynamic disposable"):
            dispvm = admin_app.new_disposable(disp_base)
            try:
                await dispvm.start()
                await self._check_ephemeral_storage(
                    admin_app.domains[dispvm.name]
                )
            finally:
                await dispvm.cleanup()

        with subtests.test(msg="named disposable"):
            dispvm = await make_vm(
                "named-disp",
                cls="DispVM",
                template=disp_base,
                auto_cleanup=False,
            )
            await dispvm.start()
            await self._check_ephemeral_storage(admin_app.domains[dispvm.name])
            await dispvm.shutdown(wait=True)
            # applied again at start, private-changes already exists
            await dispvm.start()
            await self._check_ephemeral_storage(admin_app.domains[dispvm.name])
            await dispvm.shutdown(wait=True)
            # undone at start once the feature is removed
            del disp_base.features["ephemeral-storage"]
            await dispvm.start()
            dispvm = admin_app.domains[dispvm.name]
            assert "private-changes" not in dispvm.volumes
            assert dispvm.volumes["private"].rw
            run = run_for_output
            assert await run(dispvm, "cat /sys/block/xvdb/ro") == "0"
            assert await run(dispvm, "findmnt -n -o SOURCE /rw") == "/dev/xvdb"
            await dispvm.shutdown(wait=True)

    @pytest.mark.skipif(
        not shutil.which("xdotool"), reason="xdotool not installed"
    )
    async def test_080_gui_app(
        self,
        admin_app: "AsyncQubes",
        disp_base: "AsyncVM",
    ) -> None:
        """Test that a disposable shows an xterm window, closes it on Return and
        is removed after cleanup.
        """
        dispvm = admin_app.new_disposable(disp_base)
        try:
            await dispvm.start()
            await qubes.tests.wait_for_session(dispvm)
            p = await dispvm.run_service(
                "qubes.VMShell",
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=None,
            )
            assert p.stdin is not None and p.stdout is not None
            # wait for DispVM startup:
            p.stdin.write(b"echo test\n")
            await p.stdin.drain()
            line = await p.stdout.readline()
            assert line == b"test\n"

            assert dispvm.is_running()
            try:
                window_title = "user@%s" % (dispvm.name,)
                # close xterm on Return, but after short delay, to allow
                # xdotool to send also keyup event
                p.stdin.write(
                    "xterm -e "
                    '"sh -c \'echo \\"\033]0;{}\007\\";read x;'
                    "sleep 0.1;'\"\n".format(window_title).encode()
                )
                await p.stdin.drain()
                await qubes.tests.wait_for_window(window_title)

                await asyncio.sleep(0.5)
                await qubes.tests.enter_keys_in_window(window_title, ["Return"])
                # Wait for window to close
                await qubes.tests.wait_for_window(window_title, show=False)
                p.stdin.close()
                await asyncio.wait_for(p.wait(), 30)
            except BaseException:
                with suppress(ProcessLookupError):
                    p.terminate()
                await p.wait()
                raise
            finally:
                del p
        finally:
            await dispvm.cleanup()
            dispvm_name = dispvm.name
            del dispvm

        # give it a time for shutdown + cleanup
        await asyncio.sleep(5)

        assert (
            dispvm_name not in admin_app.domains
        ), "DispVM not removed from qubes.xml"

    @staticmethod
    def _handle_editor(winid: str | bytes, copy: bool = False) -> None:
        """Type a line and save in the editor window winid, or copy its text to
        the clipboard if copy is set.

        Raise KeyError if the window is not a known editor.
        """
        with subprocess.Popen(
            ["xdotool", "getwindowname", winid], stdout=subprocess.PIPE
        ) as proc:
            stdout, _ = proc.communicate()
        window_title = (
            stdout.decode().strip().replace("(", r"\(").replace(")", r"\)")
        )
        time.sleep(1)
        if "LibreOffice" in window_title:
            # wait for actual editor (we've got splash screen)
            with subprocess.Popen(
                [
                    "xdotool",
                    "search",
                    "--sync",
                    "--onlyvisible",
                    "--all",
                    "--name",
                    "--class",
                    "disp*|Writer",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            ) as search:
                retcode = search.wait()
                if retcode == 0:
                    assert search.stdout is not None
                    winid = search.stdout.read().strip()
            time.sleep(0.5)
            subprocess.check_call(
                ["xdotool", "windowactivate", "--sync", winid]
            )
            if copy:
                subprocess.check_call(
                    [
                        "xdotool",
                        "key",
                        "--window",
                        winid,
                        "key",
                        "ctrl+a",
                        "ctrl+c",
                        "ctrl+shift+c",
                    ]
                )
            else:
                subprocess.check_call(["xdotool", "type", "Test test 2"])
                subprocess.check_call(
                    ["xdotool", "key", "--window", winid, "key", "Return"]
                )
                time.sleep(0.5)
                subprocess.check_call(
                    ["xdotool", "key", "--delay", "100", "ctrl+s", "Return"]
                )
            time.sleep(0.5)
            subprocess.check_call(["xdotool", "key", "ctrl+q"])
        elif "emacs" in window_title:
            subprocess.check_call(
                ["xdotool", "windowactivate", "--sync", winid]
            )
            if copy:
                subprocess.check_call(
                    ["xdotool", "key", "ctrl+x", "h", "alt+w", "ctrl+shift+c"]
                )
            else:
                subprocess.check_call(["xdotool", "type", "Test test 2"])
                subprocess.check_call(
                    ["xdotool", "key", "--window", winid, "key", "Return"]
                )
                time.sleep(0.5)
                subprocess.check_call(["xdotool", "key", "ctrl+x", "ctrl+s"])
            time.sleep(0.5)
            subprocess.check_call(["xdotool", "key", "ctrl+x", "ctrl+c"])
        elif "vim" in window_title or "user@" in window_title:
            subprocess.check_call(
                ["xdotool", "windowactivate", "--sync", winid]
            )
            if copy:
                raise NotImplementedError("copy not implemented for vim")
            subprocess.check_call(
                ["xdotool", "key", "i", "type", "Test test 2"]
            )
            subprocess.check_call(
                ["xdotool", "key", "--window", winid, "key", "Return"]
            )
            subprocess.check_call(
                ["xdotool", "key", "Escape", "colon", "w", "q", "Return"]
            )
        elif any(
            e in window_title
            for e in (
                "gedit",
                "KWrite",
                "Mousepad",
                "Geany",
                "Text Editor",
                "test.txt",
            )
        ):
            subprocess.check_call(
                ["xdotool", "windowactivate", "--sync", winid]
            )
            if copy:
                subprocess.check_call(
                    [
                        "xdotool",
                        "key",
                        "--window",
                        winid,
                        "key",
                        "ctrl+a",
                        "ctrl+c",
                        "ctrl+shift+c",
                    ]
                )
            else:
                subprocess.check_call(["xdotool", "type", "Test test 2"])
                subprocess.check_call(
                    ["xdotool", "key", "--window", winid, "key", "Return"]
                )
                time.sleep(0.5)
                subprocess.check_call(["xdotool", "key", "ctrl+s"])
            time.sleep(0.5)
            subprocess.check_call(["xdotool", "key", "ctrl+q"])
        else:
            raise KeyError(window_title)

    @staticmethod
    async def _whonix_ws_dispvm_confirm(action_str: str) -> tuple[bool, str]:
        """Accept the qrexec confirmation window for action_str, and return
        whether it worked and an error message.
        """
        try:
            winid = await qubes.tests.wait_for_window(
                "qrexec-policy-agent",
                search_class=True,
                include_tray=False,
                timeout=5,
            )
        except Exception:  # pylint: disable=broad-exception-caught
            return (
                False,
                "Failed to find qrexec confirmation window for "
                f"{action_str} action",
            )
        try:
            subprocess.run(
                [
                    "bash",
                    "-c",
                    "--",
                    f"xdotool windowfocus {winid}; sleep 1.1; "
                    "xdotool key enter",
                ],
                check=True,
            )
        except subprocess.CalledProcessError as err:
            return (
                False,
                "Failed to activate qrexec confirmation window for "
                "{} action: exit code {}, {}{}".format(
                    action_str, err.returncode, err.stdout, err.stderr
                ),
            )
        return (True, "")

    @pytest.mark.skipif(
        not shutil.which("xdotool"), reason="xdotool not installed"
    )
    async def test_090_edit_file(
        self,
        make_vm: "MakeVM",
        disp_base: "AsyncVM",
        template: str,
        service_procs: list[ServiceProc],
    ) -> None:
        """Test that a file edited with qvm-open-in-dvm gets the changes back in
        the source qube.
        """
        testvm1 = await make_vm(
            "vm1", template=template, default_dispvm=disp_base
        )

        await testvm1.start()
        await testvm1.run_for_stdio("echo test1 > /home/user/test.txt")

        p = await testvm1.run(
            "qvm-open-in-dvm /home/user/test.txt",
            stdin=None,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        assert p.stdout is not None
        service_procs.append(p)

        if "whonix-workstation" in template:
            dvm_confirm_rslt = await self._whonix_ws_dispvm_confirm("edit file")
            if not dvm_confirm_rslt[0]:
                pytest.fail(dvm_confirm_rslt[1])

        # if first 5 windows isn't expected editor, there is no hope
        winid = None
        for _ in range(5):
            try:
                winid = await qubes.tests.wait_for_window(
                    "disp[0-9]*",
                    search_class=True,
                    include_tray=False,
                    timeout=60,
                )
            except Exception as e:  # pylint: disable=broad-exception-caught
                try:
                    await asyncio.wait_for(p.wait(), 1)
                except asyncio.TimeoutError:
                    raise e
                stdout = await p.stdout.read()
                pytest.fail(
                    "qvm-open-in-dvm exited prematurely with {}: {!r}".format(
                        p.returncode, stdout
                    )
                )
            # let the application initialize
            await asyncio.sleep(1)
            assert winid is not None
            try:
                self._handle_editor(winid)
                break
            except KeyError:
                winid = None
        if winid is None:
            pytest.fail("Timeout waiting for editor window")

        await p.communicate()
        test_txt_content, _ = await testvm1.run_for_stdio(
            "cat /home/user/test.txt"
        )
        # Drop BOM if added by editor
        if test_txt_content.startswith(b"\xef\xbb\xbf"):
            test_txt_content = test_txt_content[3:]
        assert test_txt_content == b"Test test 2\ntest1\n"

    @staticmethod
    def _get_open_script(application: str) -> bytes:
        """Generate a script to instruct *application* to open *filename*"""
        if application == "org.gnome.Nautilus":
            return (
                "#!/usr/bin/python3\n"
                "import sys, os"
                "from dogtail import tree, config\n"
                "config.config.actionDelay = 1.0\n"
                "config.config.defaultDelay = 1.0\n"
                "config.config.searchCutoffCount = 10\n"
                "app = tree.root.application('org.gnome.Nautilus')\n"
                "app.child(os.path.basename(sys.argv[1])).doubleClick()\n"
            ).encode()
        if application in (
            "mozilla-thunderbird",
            "thunderbird",
            "org.mozilla.thunderbird",
            "net.thunderbird.Thunderbird",
        ):
            with open(
                "/usr/share/qubes/tests-data/"
                "dispvm-open-thunderbird-attachment",
                "rb",
            ) as file:
                return file.read()
        assert False

    @staticmethod
    def _get_apps_list(template: str) -> list[str]:
        """Return the app IDs in the menu of template for the first user of the
        qubes group.
        """
        try:
            # get first user in the qubes group
            qubes_grp = grp.getgrnam("qubes")
            qubes_user = pwd.getpwnam(qubes_grp.gr_mem[0])
        except KeyError:
            pytest.skip("Cannot find a user in the qubes group")

        desktop_list = os.listdir(
            os.path.join(
                qubes_user.pw_dir,
                f".local/share/qubes-appmenus/{template}/apps.templates",
            )
        )
        return [
            l[: -len(".desktop")]
            for l in desktop_list
            if l.endswith(".desktop")
        ]

    @pytest.mark.skipif(
        not shutil.which("xdotool"), reason="xdotool not installed"
    )
    async def test_100_open_in_dispvm(
        self,
        make_vm: "MakeVM",
        disp_base: "AsyncVM",
        template: str,
        service_procs: list[ServiceProc],
    ) -> None:
        """Test that a qube set to open its mail client in a disposable opens a
        file there with the right content.
        """
        if "whonix-w" in template:
            pytest.skip("whonix workstation does not have default mail client")
        testvm1 = await make_vm(
            "vm1", template=template, default_dispvm=disp_base
        )

        apps_list = self._get_apps_list(template)
        app_id = "mozilla-thunderbird"
        if "debian" in template or "whonix" in template:
            app_id = "thunderbird"
        # F40+ has org.mozilla.thunderbird
        if "org.mozilla.thunderbird" in apps_list:
            app_id = "org.mozilla.thunderbird"
        # F41+ has net.thunderbird.Thunderbird
        if "net.thunderbird.Thunderbird" in apps_list:
            app_id = "net.thunderbird.Thunderbird"

        if not app_id in apps_list:
            pytest.skip(f"{app_id} not installed in {template}")

        testvm1.features["service.app-dispvm." + app_id] = "1"
        await testvm1.start()
        await qubes.tests.wait_for_session(testvm1)
        await testvm1.run_for_stdio("echo test1 > /home/user/test.txt")

        await testvm1.run_for_stdio(
            "cat > /home/user/open-file",
            input=self._get_open_script(app_id),
        )
        await testvm1.run_for_stdio("chmod +x /home/user/open-file")

        # disable donation message as it messes with editor detection
        await testvm1.run_for_stdio(
            "cat > /etc/thunderbird/pref/test.js",
            input=b'pref("app.donation.eoy.version.viewed", 100);\n',
            user="root",
        )

        await testvm1.run_for_stdio(
            "gsettings set org.gnome.desktop.interface "
            "toolkit-accessibility true"
        )

        app = await testvm1.run_service(
            "qubes.StartApp+" + app_id, stdin=None, stdout=None, stderr=None
        )
        service_procs.append(app)

        # give application a bit of time to start
        await asyncio.sleep(3)

        try:
            await testvm1.run_for_stdio(
                "./open-file test.txt",
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
        except subprocess.CalledProcessError as err:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(app.wait(), 30)
            if app.returncode == 127:
                pytest.skip("{} not installed".format(app_id))
            pytest.fail(
                "'./open-file test.txt' failed with {}: {}{}".format(
                    err.returncode, err.stdout, err.stderr
                )
            )

        if "whonix-workstation" in template:
            dvm_confirm_rslt = await self._whonix_ws_dispvm_confirm(
                "DispVM open"
            )
            if not dvm_confirm_rslt[0]:
                pytest.fail(dvm_confirm_rslt[1])

        # if first 5 windows isn't expected editor, there is no hope
        winid = None
        for _ in range(5):
            winid = await qubes.tests.wait_for_window(
                "disp[0-9]*", search_class=True, include_tray=False, timeout=60
            )
            # let the application initialize
            await asyncio.sleep(1)
            assert winid is not None
            try:
                # copy, not modify - attachment is set as read-only
                self._handle_editor(winid, copy=True)
                break
            except KeyError:
                winid = None
        if winid is None:
            pytest.fail("Timeout waiting for editor window")

        await qubes.tests.wait_for_window_hide("editor", winid)

        with open("/var/run/qubes/qubes-clipboard.bin", "rb") as file:
            test_txt_content = file.read()
        assert test_txt_content.strip() == b"test1"

        # this doesn't really close the application, only the qrexec-client
        # process that started it; but clean it up anyway to not leak processes
        app.terminate()
        await app.wait()
