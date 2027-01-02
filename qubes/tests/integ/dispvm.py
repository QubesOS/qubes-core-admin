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
import contextlib
import grp
import os
import pwd
import subprocess
import time
import unittest
from contextlib import suppress
from shutil import which
from unittest.mock import patch, mock_open
import asyncio
import sys

import qubes.config
import qubes.tests
from qubes.log import Formatter
from qubes.tests.integ.basic import defer_tpl


class TC_04_DispVM(qubes.tests.SystemTestCase):
    def setUp(self):
        super().setUp()
        self.init_default_template()
        self.disp_base = self.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name=self.make_vm_name("dvm"),
            label="red",
        )
        self.loop.run_until_complete(self.disp_base.create_on_disk())
        self.disp_base.template_for_dispvms = True
        self.loop.run_until_complete(self.start_vm(self.disp_base))
        self.shutdown_and_wait(self.disp_base)
        self.app.default_dispvm = self.disp_base
        self.testvm = self.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name=self.make_vm_name("vm"),
            label="red",
        )
        self.loop.run_until_complete(self.testvm.create_on_disk())
        self.app.save()
        # used in test_01x
        self.startup_counter = 0

    def tearDown(self):
        self.app.default_dispvm = None
        super().tearDown()

    def wait_for_dispvm_destroy(self, dispvm_name: list):
        timeout = 20
        while dispvm_name in self.app.domains:
            self.loop.run_until_complete(asyncio.sleep(1))
            timeout -= 1
            if timeout <= 0:
                break

    def test_002_cleanup(self):
        self.loop.run_until_complete(self.testvm.start())

        try:
            stdout, _ = self.loop.run_until_complete(
                self.testvm.run_for_stdio(
                    "qvm-run-vm --dispvm bash",
                    input=b"echo test; qubesdb-read /name; echo ERROR\n",
                )
            )
        except subprocess.CalledProcessError as err:
            self.fail(
                "qvm-run-vm failed with {} code, stderr: {}".format(
                    err.returncode, err.stderr
                )
            )
        lines = stdout.decode("ascii").splitlines()
        self.assertEqual(lines[0], "test")
        dispvm_name = lines[1]
        # wait for actual DispVM destruction
        self.wait_for_dispvm_destroy(dispvm_name)
        self.assertNotIn(dispvm_name, self.app.domains)

    def test_003_cleanup_destroyed(self):
        """
        Check if DispVM is properly removed even if it terminated itself (#1660)
        :return:
        """

        self.loop.run_until_complete(self.testvm.start())

        p = self.loop.run_until_complete(
            self.testvm.run(
                "qvm-run-vm --dispvm bash; true",
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
            )
        )
        p.stdin.write(b"qubesdb-read /name\n")
        p.stdin.write(b"echo ERROR\n")
        p.stdin.write(b"sudo poweroff\n")
        # do not close p.stdin on purpose - wait to automatic disconnect when
        #  domain is destroyed
        timeout = 80
        lines_task = asyncio.ensure_future(p.stdout.read())
        self.loop.run_until_complete(asyncio.wait_for(p.wait(), timeout))
        self.loop.run_until_complete(lines_task)
        lines = lines_task.result().splitlines()
        self.assertTrue(lines, "No output received from DispVM")
        dispvm_name = lines[0]
        self.assertNotEqual(dispvm_name, b"ERROR")

        self.assertNotIn(dispvm_name, self.app.domains)

    def _count_dispvms(self, *args, **kwargs):
        # pylint: disable=unused-argument
        self.startup_counter += 1

    def test_010_failed_start(self):
        """
        Check if DispVM doesn't (attempt to) start twice.
        :return:
        """
        self.app.add_handler("domain-add", self._count_dispvms)
        self.addCleanup(
            self.app.remove_handler, "domain-add", self._count_dispvms
        )

        # make it fail to start
        self.app.default_dispvm.memory = self.app.host.memory_total * 2

        self.loop.run_until_complete(self.testvm.start())

        p = self.loop.run_until_complete(
            self.testvm.run(
                "qvm-run-vm --dispvm true",
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
            )
        )
        timeout = 120
        self.loop.run_until_complete(asyncio.wait_for(p.communicate(), timeout))
        self.assertEqual(p.returncode, 126)
        self.assertEqual(self.startup_counter, 1)

    def test_011_failed_start_timeout(self):
        """
        Check if DispVM doesn't (attempt to) start twice.
        :return:
        """
        self.app.add_handler("domain-add", self._count_dispvms)
        self.addCleanup(
            self.app.remove_handler, "domain-add", self._count_dispvms
        )

        # make it fail to start (timeout)
        self.app.default_dispvm.qrexec_timeout = 3

        self.loop.run_until_complete(self.testvm.start())

        p = self.loop.run_until_complete(
            self.testvm.run(
                "qvm-run-vm --dispvm true",
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
            )
        )
        timeout = 120
        self.loop.run_until_complete(asyncio.wait_for(p.communicate(), timeout))
        self.assertEqual(p.returncode, 126)
        self.assertEqual(self.startup_counter, 1)


class DispVMHelpersMixin:
    def setup_dispvm_nodes(self, skip_start: bool = False):
        """Initialize disp_base and related attributes. Called by child setUp"""
        for handler in self.log.root.handlers:
            handler.setFormatter(Formatter(debug=True))
        self.app.add_handler("domain-add", self._on_domain_add)
        self.addCleanup(
            self.app.remove_handler, "domain-add", self._on_domain_add
        )
        self.adminvm = self.app.domains["dom0"]
        self.disp_base = self.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name=self.make_vm_name("dvm"),
            label="red",
            template_for_dispvms=True,
        )
        self.loop.run_until_complete(self.disp_base.create_on_disk())
        self.disp_base_alt = self.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name=self.make_vm_name("dvm-alt"),
            label="red",
            template_for_dispvms=True,
        )
        self.loop.run_until_complete(self.disp_base_alt.create_on_disk())
        if not skip_start:
            start_tasks = [
                self.start_vm(self.disp_base),
                self.start_vm(self.disp_base_alt),
            ]
            self.loop.run_until_complete(asyncio.gather(*start_tasks))
            shutdown_tasks = [
                self.disp_base.shutdown(wait=True),
                self.disp_base_alt.shutdown(wait=True),
            ]
            self.loop.run_until_complete(asyncio.gather(*shutdown_tasks))
        # Setting "default_dispvm" fires the preload event before patches of
        # each test function is applied.
        if "_preload_" not in self._testMethodName:
            self.app.default_dispvm = self.disp_base
        self.cleanup_preload()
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

    def tearDown(self):  # pylint: disable=invalid-name
        self.log.info("start")
        if "gui" in self.disp_base.features:
            del self.disp_base.features["gui"]
        self.cleanup_preload()
        # See comment in setUp().
        if "_preload_" not in self._testMethodName:
            self.app.default_dispvm = None
        self.app.save()
        super().tearDown()
        self.log.info("end")

    def _run_cmd_and_log_output(self, qube, cmd, user="root", timeout=30):
        try:
            stdout, _ = self.loop.run_until_complete(
                asyncio.wait_for(
                    qube.run_for_stdio(
                        cmd, user=user, stderr=subprocess.STDOUT
                    ),
                    timeout=timeout,
                )
            )
        except subprocess.CalledProcessError as e:
            stdout = getattr(e, "stdout", str(e))
        self.log.critical("{}: {}: {}".format(qube.name, cmd, stdout))

    def _test_event_handler(
        self, vm, event, *args, **kwargs
    ):  # pylint: disable=unused-argument
        if not hasattr(self, "event_handler"):
            self.event_handler = {}
        self.log.info("%s[%s]", vm.name, event)
        self.event_handler.setdefault(vm.name, {}).setdefault(event, 0)
        self.event_handler[vm.name][event] += 1

    def _test_event_handler_remove(self, vm, event):
        if not hasattr(self, "event_handler"):
            self.event_handler = {}
        self.log.info("%s[%s]", vm.name, event)
        self.event_handler.setdefault(vm.name, {})[event] = 0

    def _test_event_was_handled(self, vm, event):
        if not hasattr(self, "event_handler"):
            self.event_handler = {}
        return self.event_handler.get(vm, {}).get(event)

    def _register_handlers(self, vm):  # pylint: disable=unused-argument
        events = [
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
        for event in events:
            vm.add_handler(event, self._test_event_handler)

    def _on_domain_add(self, app, event, vm):  # pylint: disable=unused-argument
        self._register_handlers(vm)

    async def cleanup_preload_run(self, qube, down_to=0):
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
        self.wait_for_dispvm_destroy(old_preload)

    def cleanup_preload(self):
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
            self.loop.run_until_complete(
                self.wait_preload(
                    old_preload_max, fail_on_timeout=False, timeout=20
                )
            )
            self.loop.run_until_complete(self.cleanup_preload_run(target))
            self.log.info("deleting max preload feature")
            del qube.features["preload-dispvm-max"]
        self.log.info("end")

    async def no_preload(self):
        # Trick to gather this function as an async task.
        await asyncio.sleep(0)
        self.disp_base.features["preload-dispvm-max"] = False

    def log_preload(self):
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
                self.fail("didn't preload in time")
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
                self.fail("last preloaded didn't complete in time")
        self.log.info("end")

    def wait_for_dispvm_destroy(self, dispvm_names):
        self.log.info("start")
        timeout = 20
        while True:
            if set(dispvm_names).isdisjoint(self.app.domains):
                break
            self.loop.run_until_complete(asyncio.sleep(1))
            timeout -= 1
            if timeout <= 0:
                self.fail("didn't destroy dispvm(s) in time")
        self.log.info("end")

    async def run_preload_proc(self, timeout=60):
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

    async def run_preload(self, assert_stdout: bool = True):
        self.log.info("start")
        appvm = self.disp_base
        dispvm = appvm.get_feat_preload()[0]
        dispvm = self.app.domains[dispvm]
        self.assertTrue(dispvm.is_preload)
        self.assertTrue(dispvm.features.get("internal", False))
        dispvm_name = dispvm.name
        self._test_event_handler_remove(appvm, "domain-preload-dispvm-start")
        self._test_event_handler_remove(dispvm, "domain-unpaused")

        stdout = await self.run_preload_proc(timeout=appvm.qrexec_timeout)
        if assert_stdout:
            self.assertEqual(stdout, dispvm_name)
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
            with self.subTest(
                assert_type=assert_type, qube=qube, event=event, test=test
            ):
                if test:
                    event_result = self._test_event_was_handled(qube, event)
                    if assert_type:
                        self.assertTrue(event_result)
                    else:
                        self.assertFalse(event_result)
        delay = appvm.get_feat_preload_delay()
        await asyncio.sleep(abs(delay))
        next_preload_list = appvm.get_feat_preload()
        self.assertTrue(next_preload_list)
        self.assertNotIn(dispvm_name, next_preload_list)
        self.log.info("end")


class TC_10_DispVM_Misc(DispVMHelpersMixin, qubes.tests.SystemTestCase):
    """
    Tests that are not preloaded disposable specific, or template specific.
    """

    def setUp(self):  # pylint: disable=invalid-name
        self.log.info("start")
        super().setUp()
        self.init_default_template()
        self.template = self.app.default_template
        self.setup_dispvm_nodes(skip_start=True)
        self.log.info("end")

    async def gen_named(self):
        dispvm = self.app.add_new_vm(
            qubes.vm.dispvm.DispVM,
            template=self.disp_base,
            auto_cleanup=False,
            name=self.make_vm_name("named-disp"),
        )
        await dispvm.create_on_disk()
        return dispvm

    async def gen_unnamed(self):
        dispvm = await qubes.vm.dispvm.DispVM.from_appvm(self.disp_base)
        return dispvm

    async def gen_disp(self, named: bool):
        if named:
            return await self.gen_named()
        return await self.gen_unnamed()

    @contextlib.asynccontextmanager
    async def _test_cleanup(
        self,
        dispvm: qubes.vm.dispvm.DispVM,
        removed: bool,
        early_cleanup: bool,
        skip_cleanup: bool = False,
    ):
        name = dispvm.name
        try:
            yield
        finally:
            if not skip_cleanup and early_cleanup:
                await dispvm.cleanup()
            if removed:
                self._test_event_was_handled(dispvm, "domain-shutdown")
                self.assertTrue(name not in self.app.domains)
            else:
                self.assertTrue(name in self.app.domains)
            if not skip_cleanup and not early_cleanup:
                await dispvm.cleanup()

    async def _test_cleanup_not_running(self, named: bool):
        self.log.info("cleanup while not running")
        dispvm = await self.gen_disp(named=named)
        async with self._test_cleanup(
            dispvm=dispvm,
            removed=True,
            early_cleanup=True,
        ):
            pass

    async def _test_cleanup_running(self, named: bool):
        self.log.info("cleanup while running")
        dispvm = await self.gen_disp(named=named)
        async with self._test_cleanup(
            dispvm=dispvm, removed=True, early_cleanup=True
        ):
            await dispvm.start()

    async def _test_cleanup_on_shutdown(self, named: bool):
        self.log.info("cleanup while running triggered by shutdown")
        dispvm = await self.gen_disp(named=named)
        async with self._test_cleanup(
            dispvm=dispvm,
            removed=dispvm.auto_cleanup,
            early_cleanup=False,
            skip_cleanup=dispvm.auto_cleanup,
        ):
            await dispvm.start()
            await dispvm.kill()

    async def _test_cleanup_failed_start(self, named: bool):
        self.log.info("insufficient memory reserve (early startup failure)")
        dispvm = await self.gen_disp(named=named)
        unpatched_open = open

        def mock_open_mem_raise(file, *args, **kwargs):
            if file == qubes.config.qmemman_avail_mem_file:
                raise FileNotFoundError(2, "No such file or directory", file)
            return unpatched_open(file, *args, **kwargs)

        dispvm.memory = self.app.host.memory_total * 2
        with patch("builtins.open", side_effect=mock_open_mem_raise):
            async with self._test_cleanup(
                dispvm=dispvm,
                removed=dispvm.auto_cleanup,
                early_cleanup=False,
                skip_cleanup=dispvm.auto_cleanup,
            ):
                with contextlib.suppress(qubes.exc.QubesMemoryError):
                    await dispvm.start()
                self.log.info("post start")

    async def _test_cleanup_cancel_start(self, named: bool):
        self.log.info(
            "cancel startup by killing domain before domain is started"
        )
        dispvm = await self.gen_disp(named=named)

        async def _kill_on_pre_spawn(*_args, **_kwargs):
            dispvm.log.info("domain-pre-spawn awaiting kill()")
            await dispvm.kill()
            dispvm.log.info("domain-pre-spawn completed kill()")

        dispvm.add_handler("domain-pre-spawn", _kill_on_pre_spawn)
        async with self._test_cleanup(
            dispvm=dispvm,
            removed=dispvm.auto_cleanup,
            early_cleanup=False,
            skip_cleanup=dispvm.auto_cleanup,
        ):
            with contextlib.suppress(asyncio.CancelledError):
                await dispvm.start()
            self.log.info("post start")

    def test_000_named_disp_shutdown(self):
        """Test shutdown of named disposable."""
        self.loop.run_until_complete(self._test_000_named_disp_shutdown())

    async def _test_000_named_disp_shutdown(self):
        # pylint: disable=unspecified-encoding
        self.log.info("start")
        named = True
        with self.subTest(msg="Cleanup if not running"):
            await self._test_cleanup_not_running(named=named)
        with self.subTest(msg="Cleanup if running"):
            await self._test_cleanup_running(named=named)
        with self.subTest(msg="Do not cleanup if exception raised on startup"):
            await self._test_cleanup_failed_start(named=named)
        with self.subTest(msg="Do not cleanup if killing on startup"):
            await self._test_cleanup_cancel_start(named=named)
        with self.subTest(msg="Do not cleanup if shutting down"):
            await self._test_cleanup_on_shutdown(named=named)
        self.log.info("end")

    def test_001_unnamed_disp_shutdown(self):
        """Test shutdown of unnamed disposable."""
        self.loop.run_until_complete(self._test_001_unnamed_disp_shutdown())

    async def _test_001_unnamed_disp_shutdown(self):
        # pylint: disable=unspecified-encoding
        self.log.info("start")
        named = False
        with self.subTest(msg="Cleanup if not running"):
            await self._test_cleanup_not_running(named=named)
        with self.subTest(msg="Cleanup if running"):
            await self._test_cleanup_running(named=named)
        with self.subTest(msg="Cleanup failed startup: exception raise"):
            await self._test_cleanup_failed_start(named=named)
        with self.subTest(msg="Cleanup failed startup: kill requested"):
            await self._test_cleanup_cancel_start(named=named)
        with self.subTest(msg="Cleanup if shutting down"):
            await self._test_cleanup_on_shutdown(named=named)
        self.log.info("end")


class TC_20_DispVMMixin(DispVMHelpersMixin):
    def setUp(self):  # pylint: disable=invalid-name
        self.log.info("start")
        super().setUp()
        if "whonix-g" in self.template:
            self.skipTest(
                "whonix gateway is not supported as DisposableVM Template"
            )
        self.init_default_template(self.template)
        self.setup_dispvm_nodes()
        self.log.info("end")

    def test_010_dvm_run_simple(self):
        dispvm = self.loop.run_until_complete(
            qubes.vm.dispvm.DispVM.from_appvm(self.disp_base)
        )
        try:
            self.loop.run_until_complete(dispvm.start())
            stdout, _ = self.loop.run_until_complete(
                dispvm.run_service_for_stdio(
                    "qubes.VMShell", input=b"echo test"
                )
            )
            self.assertEqual(stdout, b"test\n")
        finally:
            self.loop.run_until_complete(dispvm.cleanup())

    def test_013_preload_gui(self):
        """Test preloading with GUI feature enabled and use after
        completion."""
        self.loop.run_until_complete(self._test_013_preload_gui())

    async def _test_013_preload_gui(self):
        self.log.info("start")
        preload_max = 1
        self.disp_base.features["gui"] = True
        self.disp_base.features["preload-dispvm-max"] = str(preload_max)
        await self.wait_preload(preload_max)
        self.preload_cmd.insert(1, "--service")
        self.preload_cmd[-1] = "qubes.WaitForSession"
        await self.run_preload(assert_stdout=False)
        self.log.info("end")

    def test_014_preload_nogui(self):
        """Test preloading with GUI feature disabled and use before
        completion."""
        self.loop.run_until_complete(self._test_014_preload_nogui())

    async def _test_014_preload_nogui(self):
        self.log.info("start")
        preload_max = 1
        self.disp_base.features["gui"] = False
        self.disp_base.features["preload-dispvm-max"] = str(preload_max)
        await self.wait_preload(preload_max, wait_completion=False)
        self.preload_cmd.insert(1, "--no-gui")
        self.preload_cmd.insert(1, "--service")
        self.preload_cmd[-1] = "qubes.WaitForRunningSystem"
        await self.run_preload(assert_stdout=False)
        self.log.info("end")

    async def _run_for_output(self, vm, cmd, user="root"):
        stdout, _ = await asyncio.wait_for(
            vm.run_for_stdio(cmd, user=user), timeout=30
        )
        return stdout.decode().strip()

    async def _check_ephemeral_storage(self, dispvm):
        for name in ("root", "private"):
            self.assertFalse(dispvm.volumes[name].rw, name)
        self.assertTrue(dispvm.volumes["volatile"].ephemeral)
        changes = dispvm.volumes["private-changes"]
        self.assertTrue(changes.rw)
        self.assertTrue(changes.ephemeral)
        run = self._run_for_output
        self.assertEqual(
            await run(dispvm, "qubesdb-read /qubes-ephemeral-storage"), "1"
        )
        self.assertEqual(await run(dispvm, "cat /sys/block/xvdb/ro"), "1")
        self.assertEqual(
            await run(
                dispvm,
                "if dd if=/dev/xvdb of=/dev/xvdb bs=4096 count=1 "
                "conv=notrunc oflag=direct 2>/dev/null; "
                "then echo written; else echo refused; fi",
            ),
            "refused",
        )
        self.assertEqual(
            int(await run(dispvm, "cat /sys/block/xvde/size")) * 512,
            changes.size,
        )
        slaves = await run(
            dispvm,
            "ls /sys/block/$(basename $(readlink -f "
            "/dev/mapper/snapshot-private))/slaves",
        )
        self.assertEqual(slaves.split(), ["xvdb", "xvde"])
        self.assertEqual(
            await run(dispvm, "findmnt -n -o SOURCE /rw"),
            "/dev/mapper/snapshot-private",
        )
        self.assertEqual(
            await run(dispvm, "cat /home/user/dvm-file", user="user"),
            "from dvm",
        )
        self.assertEqual(
            await run(
                dispvm,
                "echo from disp > /home/user/disp-file && "
                "cat /home/user/disp-file",
                user="user",
            ),
            "from disp",
        )

    def test_020_ephemeral_storage(self):
        """Private changes go to an ephemeral volume, xvdb stays read-only"""
        self.loop.run_until_complete(self._test_020_ephemeral_storage())

    async def _test_020_ephemeral_storage(self):
        self.log.info("start")
        if not self.disp_base.features.check_with_template(
            "supported-feature.ephemeral-storage", False
        ):
            self.skipTest("template does not support ephemeral-storage")
        await self.disp_base.start()
        await self._run_for_output(
            self.disp_base, "echo from dvm > /home/user/dvm-file", user="user"
        )
        await self.disp_base.shutdown(wait=True)
        self.disp_base.features["ephemeral-storage"] = True
        self.assertTrue(self.disp_base.volumes["private"].rw)

        with self.subTest(msg="dynamic disposable"):
            dispvm = await qubes.vm.dispvm.DispVM.from_appvm(self.disp_base)
            try:
                await dispvm.start()
                await self._check_ephemeral_storage(dispvm)
            finally:
                await dispvm.cleanup()

        with self.subTest(msg="named disposable"):
            dispvm = self.app.add_new_vm(
                qubes.vm.dispvm.DispVM,
                template=self.disp_base,
                auto_cleanup=False,
                name=self.make_vm_name("named-disp"),
            )
            await dispvm.create_on_disk()
            await dispvm.start()
            await self._check_ephemeral_storage(dispvm)
            await dispvm.shutdown(wait=True)
            # applied again at start, private-changes already exists
            await dispvm.start()
            await self._check_ephemeral_storage(dispvm)
            await dispvm.shutdown(wait=True)
            # undone at start once the feature is removed
            del self.disp_base.features["ephemeral-storage"]
            await dispvm.start()
            self.assertNotIn("private-changes", dispvm.volumes)
            self.assertTrue(dispvm.volumes["private"].rw)
            run = self._run_for_output
            self.assertEqual(await run(dispvm, "cat /sys/block/xvdb/ro"), "0")
            self.assertEqual(
                await run(dispvm, "findmnt -n -o SOURCE /rw"), "/dev/xvdb"
            )
            await dispvm.shutdown(wait=True)
        self.log.info("end")

    @unittest.skipUnless(which("xdotool"), "xdotool not installed")
    def test_080_gui_app(self):
        dispvm = self.loop.run_until_complete(
            qubes.vm.dispvm.DispVM.from_appvm(self.disp_base)
        )
        try:
            self.loop.run_until_complete(dispvm.start())
            self.loop.run_until_complete(self.wait_for_session(dispvm))
            p = self.loop.run_until_complete(
                dispvm.run_service(
                    "qubes.VMShell",
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                )
            )
            # wait for DispVM startup:
            p.stdin.write(b"echo test\n")
            self.loop.run_until_complete(p.stdin.drain())
            line = self.loop.run_until_complete(p.stdout.readline())
            self.assertEqual(line, b"test\n")

            self.assertTrue(dispvm.is_running())
            try:
                window_title = "user@%s" % (dispvm.name,)
                # close xterm on Return, but after short delay, to allow
                # xdotool to send also keyup event
                p.stdin.write(
                    "xterm -e "
                    '"sh -c \'echo \\"\033]0;{}\007\\";read x;'
                    "sleep 0.1;'\"\n".format(window_title).encode()
                )
                self.loop.run_until_complete(p.stdin.drain())
                self.wait_for_window(window_title)

                time.sleep(0.5)
                self.enter_keys_in_window(window_title, ["Return"])
                # Wait for window to close
                self.wait_for_window(window_title, show=False)
                p.stdin.close()
                self.loop.run_until_complete(asyncio.wait_for(p.wait(), 30))
            except:
                with suppress(ProcessLookupError):
                    p.terminate()
                self.loop.run_until_complete(p.wait())
                raise
            finally:
                del p
        finally:
            self.loop.run_until_complete(dispvm.cleanup())
            dispvm_name = dispvm.name
            del dispvm

        # give it a time for shutdown + cleanup
        self.loop.run_until_complete(asyncio.sleep(5))

        self.assertNotIn(
            dispvm_name, self.app.domains, "DispVM not removed from qubes.xml"
        )

    def _handle_editor(self, winid, copy=False):
        with subprocess.Popen(
            ["xdotool", "getwindowname", winid], stdout=subprocess.PIPE
        ) as proc:
            window_title, _ = proc.communicate()
        window_title = (
            window_title.decode()
            .strip()
            .replace("(", r"\(")
            .replace(")", r"\)")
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

    def _whonix_ws_dispvm_confirm(self, action_str):
        try:
            winid = self.wait_for_window(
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

    @unittest.skipUnless(which("xdotool"), "xdotool not installed")
    def test_090_edit_file(self):
        self.testvm1 = self.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name=self.make_vm_name("vm1"),
            label="red",
            template=self.app.domains[self.template],
        )
        self.loop.run_until_complete(self.testvm1.create_on_disk())
        self.app.save()

        self.loop.run_until_complete(self.testvm1.start())
        self.loop.run_until_complete(
            self.testvm1.run_for_stdio("echo test1 > /home/user/test.txt")
        )

        p = self.loop.run_until_complete(
            self.testvm1.run(
                "qvm-open-in-dvm /home/user/test.txt",
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
        )

        if "whonix-workstation" in self.template:
            dvm_confirm_rslt = self._whonix_ws_dispvm_confirm("edit file")
            if not dvm_confirm_rslt[0]:
                self.fail(dvm_confirm_rslt[1])

        # if first 5 windows isn't expected editor, there is no hope
        winid = None
        for _ in range(5):
            try:
                winid = self.wait_for_window(
                    "disp[0-9]*",
                    search_class=True,
                    include_tray=False,
                    timeout=60,
                )
            except Exception as e:  # pylint: disable=broad-exception-caught
                try:
                    self.loop.run_until_complete(asyncio.wait_for(p.wait(), 1))
                except asyncio.TimeoutError:
                    raise e
                stdout = self.loop.run_until_complete(p.stdout.read())
                self.fail(
                    "qvm-open-in-dvm exited prematurely with {}: {}".format(
                        p.returncode, stdout
                    )
                )
            # let the application initialize
            self.loop.run_until_complete(asyncio.sleep(1))
            try:
                self._handle_editor(winid)
                break
            except KeyError:
                winid = None
        if winid is None:
            self.fail("Timeout waiting for editor window")

        self.loop.run_until_complete(p.communicate())
        test_txt_content, _ = self.loop.run_until_complete(
            self.testvm1.run_for_stdio("cat /home/user/test.txt")
        )
        # Drop BOM if added by editor
        if test_txt_content.startswith(b"\xef\xbb\xbf"):
            test_txt_content = test_txt_content[3:]
        self.assertEqual(test_txt_content, b"Test test 2\ntest1\n")

    def _get_open_script(self, application):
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

    def _get_apps_list(self, template):
        try:
            # get first user in the qubes group
            qubes_grp = grp.getgrnam("qubes")
            qubes_user = pwd.getpwnam(qubes_grp.gr_mem[0])
        except KeyError:
            self.skipTest("Cannot find a user in the qubes group")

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

    @unittest.skipUnless(which("xdotool"), "xdotool not installed")
    def test_100_open_in_dispvm(self):
        if "whonix-w" in self.template:
            self.skipTest(
                "whonix workstation does not have default mail client"
            )
        self.testvm1 = self.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name=self.make_vm_name("vm1"),
            label="red",
            template=self.app.domains[self.template],
        )
        self.loop.run_until_complete(self.testvm1.create_on_disk())
        self.app.save()

        apps_list = self._get_apps_list(self.template)
        app_id = "mozilla-thunderbird"
        if "debian" in self.template or "whonix" in self.template:
            app_id = "thunderbird"
        # F40+ has org.mozilla.thunderbird
        if "org.mozilla.thunderbird" in apps_list:
            app_id = "org.mozilla.thunderbird"
        # F41+ has net.thunderbird.Thunderbird
        if "net.thunderbird.Thunderbird" in apps_list:
            app_id = "net.thunderbird.Thunderbird"

        if not app_id in apps_list:
            self.skipTest(f"{app_id} not installed in {self.template}")

        self.testvm1.features["service.app-dispvm." + app_id] = "1"
        self.loop.run_until_complete(self.testvm1.start())
        self.loop.run_until_complete(self.wait_for_session(self.testvm1))
        self.loop.run_until_complete(
            self.testvm1.run_for_stdio("echo test1 > /home/user/test.txt")
        )

        self.loop.run_until_complete(
            self.testvm1.run_for_stdio(
                "cat > /home/user/open-file",
                input=self._get_open_script(app_id),
            )
        )
        self.loop.run_until_complete(
            self.testvm1.run_for_stdio("chmod +x /home/user/open-file")
        )

        # disable donation message as it messes with editor detection
        self.loop.run_until_complete(
            self.testvm1.run_for_stdio(
                "cat > /etc/thunderbird/pref/test.js",
                input=b'pref("app.donation.eoy.version.viewed", 100);\n',
                user="root",
            )
        )

        self.loop.run_until_complete(
            self.testvm1.run_for_stdio(
                "gsettings set org.gnome.desktop.interface "
                "toolkit-accessibility true"
            )
        )

        app = self.loop.run_until_complete(
            self.testvm1.run_service("qubes.StartApp+" + app_id)
        )
        # give application a bit of time to start
        self.loop.run_until_complete(asyncio.sleep(3))

        try:
            self.loop.run_until_complete(
                self.testvm1.run_for_stdio(
                    "./open-file test.txt",
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                )
            )
        except subprocess.CalledProcessError as err:
            with contextlib.suppress(asyncio.TimeoutError):
                self.loop.run_until_complete(asyncio.wait_for(app.wait(), 30))
            if app.returncode == 127:
                self.skipTest("{} not installed".format(app_id))
            self.fail(
                "'./open-file test.txt' failed with {}: {}{}".format(
                    err.returncode, err.stdout, err.stderr
                )
            )

        if "whonix-workstation" in self.template:
            dvm_confirm_rslt = self._whonix_ws_dispvm_confirm("DispVM open")
            if not dvm_confirm_rslt[0]:
                self.fail(dvm_confirm_rslt[1])

        # if first 5 windows isn't expected editor, there is no hope
        winid = None
        for _ in range(5):
            winid = self.wait_for_window(
                "disp[0-9]*", search_class=True, include_tray=False, timeout=60
            )
            # let the application initialize
            self.loop.run_until_complete(asyncio.sleep(1))
            try:
                # copy, not modify - attachment is set as read-only
                self._handle_editor(winid, copy=True)
                break
            except KeyError:
                winid = None
        if winid is None:
            self.fail("Timeout waiting for editor window")

        self.loop.run_until_complete(
            self.wait_for_window_hide_coro("editor", winid)
        )

        with open("/var/run/qubes/qubes-clipboard.bin", "rb") as file:
            test_txt_content = file.read()
        self.assertEqual(test_txt_content.strip(), b"test1")

        # this doesn't really close the application, only the qrexec-client
        # process that started it; but clean it up anyway to not leak processes
        app.terminate()
        self.loop.run_until_complete(app.wait())


class TC_21_DispVM_Preload(DispVMHelpersMixin, qubes.tests.SystemTestCase):
    """
    Template-independent DisposableVM preload tests.

    These tests do not depend on the template OS and previously ran once
    per template (Debian/Fedora/Whonix), unnecessarily slowing down the
    integration test suite. They execute only once on the default template.
    """

    def setUp(self):  # pylint: disable=invalid-name
        self.log.info("start")
        super().setUp()
        self.init_default_template()
        self.template = self.app.default_template
        self.setup_dispvm_nodes()
        self.log.info("end")

    def test_000_defer_tpl_of_disp_tpl(self):
        """Test deferred template of disposable template."""
        self.loop.run_until_complete(self._test_000_defer_tpl_of_disp_tpl())

    async def _test_000_defer_tpl_of_disp_tpl(self):
        await defer_tpl(test_case=self, qube=self.disp_base)

    def test_001_defer_tpl_of_disp_tpl_with_running_disp(self):
        """Test deferred template of disposable template while there are
        disposables running."""
        self.loop.run_until_complete(
            self._test_001_defer_tpl_of_disp_tpl_with_running_disp()
        )

    async def _test_001_defer_tpl_of_disp_tpl_with_running_disp(self):
        dispvm = self.app.add_new_vm(
            qubes.vm.dispvm.DispVM,
            template=self.disp_base,
            auto_cleanup=False,
            name=self.make_vm_name("named-disp"),
        )
        halted_dispvm = self.app.add_new_vm(
            qubes.vm.dispvm.DispVM,
            template=self.disp_base,
            auto_cleanup=False,
            name=self.make_vm_name("named-disp-halted"),
        )
        assert isinstance(dispvm, qubes.vm.dispvm.DispVM)
        assert isinstance(halted_dispvm, qubes.vm.dispvm.DispVM)
        await dispvm.create_on_disk()
        await halted_dispvm.create_on_disk()
        await dispvm.start()
        await defer_tpl(test_case=self, qube=self.disp_base)

    def test_002_defer_tpl_of_unnamed_disp(self):
        """Test deferred template of unnamed disposable."""
        self.loop.run_until_complete(self._test_002_defer_tpl_of_unnamed_disp())

    async def _test_002_defer_tpl_of_unnamed_disp(self):
        dispvm = await qubes.vm.dispvm.DispVM.from_appvm(self.disp_base)
        assert isinstance(dispvm, qubes.vm.dispvm.DispVM)
        self.assertTrue(dispvm.auto_cleanup)
        dispvm.template = self.disp_base_alt
        await dispvm.start()
        with self.assertRaises(qubes.exc.QubesVMNotHaltedError):
            dispvm.template = self.disp_base

    def test_002_defer_tpl_of_disp(self):
        """Test deferred template of disposable."""
        self.loop.run_until_complete(self._test_002_defer_tpl_of_disp())

    async def _test_002_defer_tpl_of_disp(self):
        dispvm = self.app.add_new_vm(
            qubes.vm.dispvm.DispVM,
            template=self.disp_base,
            auto_cleanup=False,
            name=self.make_vm_name("named-disp"),
        )
        assert isinstance(dispvm, qubes.vm.dispvm.DispVM)
        await dispvm.create_on_disk()
        await defer_tpl(test_case=self, qube=dispvm)

    def test_003_defer_tpl_of_disp_with_standalone_template(self):
        """Test deferred template of disposable with standalone as template."""
        self.loop.run_until_complete(
            self._test_003_defer_tpl_of_disp_with_standalone_template()
        )

    async def _test_003_defer_tpl_of_disp_with_standalone_template(self):
        standalone_disposable_template = self.app.add_new_vm(
            qubes.vm.standalonevm.StandaloneVM,
            name=self.make_vm_name("std-dvm"),
            label="red",
            template_for_dispvms=True,
        )
        await standalone_disposable_template.create_on_disk()
        dispvm = self.app.add_new_vm(
            qubes.vm.dispvm.DispVM,
            template=self.disp_base,
            auto_cleanup=False,
            name=self.make_vm_name("named-disp"),
        )
        assert isinstance(dispvm, qubes.vm.dispvm.DispVM)
        await dispvm.create_on_disk()
        await defer_tpl(test_case=self, qube=dispvm)

    def test_004_defer_tpl_of_disp_with_std_tpl_and_running_disp(self):
        """Test deferred template of disposable with standalone as template
        and a running disposable."""
        self.loop.run_until_complete(
            self._test_004_defer_tpl_of_disp_with_std_tpl_and_running_disp()
        )

    async def _test_004_defer_tpl_of_disp_with_std_tpl_and_running_disp(self):
        standalone_disposable_template = self.app.add_new_vm(
            qubes.vm.standalonevm.StandaloneVM,
            name=self.make_vm_name("std-dvm"),
            label="red",
            template_for_dispvms=True,
        )
        await standalone_disposable_template.create_on_disk()
        dispvm = self.app.add_new_vm(
            qubes.vm.dispvm.DispVM,
            template=self.disp_base,
            auto_cleanup=False,
            name=self.make_vm_name("named-disp"),
        )
        halted_dispvm = self.app.add_new_vm(
            qubes.vm.dispvm.DispVM,
            template=self.disp_base,
            auto_cleanup=False,
            name=self.make_vm_name("named-disp-halted"),
        )
        assert isinstance(dispvm, qubes.vm.dispvm.DispVM)
        assert isinstance(halted_dispvm, qubes.vm.dispvm.DispVM)
        await dispvm.create_on_disk()
        await dispvm.start()
        await halted_dispvm.create_on_disk()
        await defer_tpl(test_case=self, qube=self.disp_base)

    def test_011_preload_reject_max(self):
        """Test preloading when max has been reached"""
        self.loop.run_until_complete(
            qubes.vm.dispvm.DispVM.from_appvm(self.disp_base, preload=True)
        )
        self.assertEqual(0, len(self.disp_base.get_feat_preload()))

    def test_012_preload_low_mem(self):
        """Test preloading with low memory"""
        self.loop.run_until_complete(self._test_012_preload_low_mem())

    async def _test_012_preload_low_mem(self):
        # pylint: disable=unspecified-encoding
        self.log.info("start")
        unpatched_open = open
        memory = int(getattr(self.disp_base, "memory", 0) * 1024**2)

        def mock_open_mem(file, *args, **kwargs):
            if file == qubes.config.qmemman_avail_mem_file:
                return mock_open(read_data=str(memory))()
            return unpatched_open(file, *args, **kwargs)

        def mock_open_mem_threshold(file, *args, **kwargs):
            if file == qubes.config.qmemman_avail_mem_file:
                return mock_open(read_data=str(memory * 2))()
            return unpatched_open(file, *args, **kwargs)

        preload_max = 2
        with patch("builtins.open", side_effect=mock_open_mem):
            self.log.info("low mem standard")
            self.disp_base.features["preload-dispvm-max"] = str(preload_max)
            await self.wait_preload(
                preload_max, fail_on_timeout=False, timeout=15
            )
            self.assertEqual(1, len(self.disp_base.get_feat_preload()))
            # Nothing will be done here, just to prepare to the next test.
            self.disp_base.features["preload-dispvm-max"] = str(preload_max - 1)

        with patch("builtins.open", side_effect=mock_open_mem_threshold):
            self.log.info("low mem threshold")
            self.adminvm.features["preload-dispvm-threshold"] = memory
            self.disp_base.features["preload-dispvm-max"] = str(preload_max)
            await self.wait_preload(
                preload_max, fail_on_timeout=False, timeout=15
            )
            self.assertEqual(1, len(self.disp_base.get_feat_preload()))

    def test_012_preload_low_mem_early_startup(self):
        """Test preloading with low memory on early startup"""
        self.loop.run_until_complete(
            self._test_012_preload_low_mem_early_startup()
        )

    async def _test_012_preload_low_mem_early_startup(self):
        # pylint: disable=unspecified-encoding
        self.log.info("start")
        unpatched_open = open

        def mock_open_mem_raise(file, *args, **kwargs):
            if file == qubes.config.qmemman_avail_mem_file:
                raise FileNotFoundError(2, "No such file or directory", file)
            return unpatched_open(file, *args, **kwargs)

        preload_max = 2
        with patch("builtins.open", side_effect=mock_open_mem_raise):
            self.log.info("insufficient memory reserve (early startup failure)")
            old_memory = self.disp_base.memory
            old_dispvms = [
                qube.name
                for qube in self.app.domains
                if getattr(qube, "is_preload", False)
            ]
            self.disp_base.memory = self.app.host.memory_total * 2
            self.disp_base.features["preload-dispvm-max"] = str(preload_max)
            await self.wait_preload(
                preload_max, fail_on_timeout=False, timeout=15
            )
            self.assertEqual(0, len(self.disp_base.get_feat_preload()))
            new_dispvms = [
                qube.name
                for qube in self.app.domains
                if getattr(qube, "is_preload", False)
            ]
            self.assertEqual(new_dispvms, old_dispvms)

        # Nothing will be done here, just to prepare to the next test.
        self.disp_base.features["preload-dispvm-max"] = "0"
        with patch("builtins.open", side_effect=mock_open_mem_raise):
            self.log.info("enough memory reserve but no avail-mem file")
            self.disp_base.memory = old_memory
            self.disp_base.features["preload-dispvm-max"] = str(preload_max)
            await self.wait_preload(preload_max)
            self.assertEqual(2, len(self.disp_base.get_feat_preload()))

        self.log.info("end")

    def test_015_preload_race_more(self):
        """Test race requesting multiple preloaded qubes"""
        self.loop.run_until_complete(self._test_015_preload_race_more())

    async def _test_015_preload_race_more(self):
        self.log.info("start")
        preload_max = 3
        self.disp_base.features["preload-dispvm-max"] = str(preload_max)
        await self.wait_preload(preload_max)
        old_preload = self.disp_base.get_feat_preload()
        tasks = [
            self.run_preload_proc(timeout=self.disp_base.qrexec_timeout)
            for _ in range(preload_max)
        ]
        targets = await asyncio.gather(*tasks)
        await self.wait_preload(preload_max)
        preload_dispvm = self.disp_base.get_feat_preload()
        self.assertTrue(set(old_preload).isdisjoint(preload_dispvm))
        self.assertEqual(len(targets), preload_max)
        self.assertEqual(len(targets), len(set(targets)))
        self.log.info("end")

    def test_016_preload_race_less(self):
        """Test race requesting preloaded qube while the maximum is zeroed."""
        self.loop.run_until_complete(self._test_016_preload_race_less())

    async def _test_016_preload_race_less(self):
        self.log.info("start")
        preload_max = 1
        self.disp_base.features["preload-dispvm-max"] = str(preload_max)
        await self.wait_preload(preload_max, wait_completion=False)
        tasks = [
            self.run_preload_proc(timeout=self.disp_base.qrexec_timeout),
            self.no_preload(),
        ]
        target = await asyncio.gather(*tasks)
        target_dispvm = target[0]
        self.assertTrue(target_dispvm.startswith("disp"))
        self.log.info("end")

    def test_017_preload_autostart(self):
        """The script triggers the API call 'admin.vm.CreateDisposable+preload'
        which is responsible for bootstrapping."""
        self.log.info("start")
        self.app.default_dispvm = self.disp_base

        self.log.info("must not change as max is 0")
        proc = self.loop.run_until_complete(
            asyncio.create_subprocess_exec("/usr/lib/qubes/preload-dispvm")
        )
        self.loop.run_until_complete(
            asyncio.wait_for(proc.communicate(), timeout=10)
        )
        self.assertEqual(self.disp_base.get_feat_preload(), [])

        preload_max = 1
        self.log.info("must not change existing preloaded disposables")
        self.disp_base.features["preload-dispvm-max"] = str(preload_max)
        self.loop.run_until_complete(self.wait_preload(preload_max))
        old_preload = self.disp_base.get_feat_preload()
        proc = self.loop.run_until_complete(
            asyncio.create_subprocess_exec("/usr/lib/qubes/preload-dispvm")
        )
        self.loop.run_until_complete(asyncio.wait_for(proc.wait(), timeout=10))
        preload_dispvm = self.disp_base.get_feat_preload()
        self.assertEqual(
            old_preload,
            preload_dispvm,
            msg=f"old_preload={old_preload} preload_dispvm={preload_dispvm}",
        )

        preload_max += 1
        self.log.info("global refill must work")
        self.adminvm.features["preload-dispvm-max"] = str(preload_max)
        self.loop.run_until_complete(self.wait_preload(preload_max))
        old_old_preload = self.disp_base.get_feat_preload()
        self.loop.run_until_complete(
            self.cleanup_preload_run(self.disp_base, down_to=preload_max - 1)
        )
        old_preload = self.disp_base.get_feat_preload()
        self.assertEqual(len(old_preload), preload_max - 1)
        self.assertIn(old_preload[0], old_old_preload)
        proc = self.loop.run_until_complete(
            asyncio.create_subprocess_exec("/usr/lib/qubes/preload-dispvm")
        )
        try:
            self.loop.run_until_complete(
                asyncio.wait_for(proc.wait(), timeout=40)
            )
        except asyncio.TimeoutError:
            debug_preload = self.disp_base.get_feat_preload()
            for qube in debug_preload:
                qube = self.app.domains[qube]
                if qube.is_paused():
                    self.loop.run_until_complete(
                        asyncio.wait_for(qube.unpause(), timeout=5)
                    )
                self._run_cmd_and_log_output(
                    qube, "systemtl --user is-system-running", user="user"
                )
                self._run_cmd_and_log_output(
                    qube, "systemtl is-system-running", user="root"
                )
                self._run_cmd_and_log_output(
                    qube, "systemd-analyze --no-pager --user blame", user="user"
                )
                self._run_cmd_and_log_output(
                    qube, "systemd-analyze --no-pager blame", user="root"
                )
                self._run_cmd_and_log_output(
                    qube, "journalctl --no-pager --user", user="user"
                )
                self._run_cmd_and_log_output(
                    qube, "journalctl --no-pager", user="root"
                )
            raise
        preload_dispvm = self.disp_base.get_feat_preload()
        self.assertIn(old_preload[0], preload_dispvm)
        self.assertEqual(len(preload_dispvm), preload_max)

        self.app.default_dispvm = None
        self.log.info("end")

    def test_018_preload_global(self):
        """Tweak global preload setting and global dispvm."""
        self.loop.run_until_complete(self._test_018_preload_global())

    async def _test_018_preload_global(self):
        self.log.info("start")
        self.log_preload()
        preload_max = 1

        self.log.info("set global dispvm")
        self.app.default_dispvm = self.disp_base
        self.log.info("set global feat, state must change")
        self.adminvm.features["preload-dispvm-max"] = str(preload_max)
        await self.wait_preload(preload_max)

        self.log_preload()
        self.log.info("set local feat, state must not change")
        preload_max += 1
        self.disp_base.features["preload-dispvm-max"] = str(preload_max)
        await self.wait_preload(preload_max, fail_on_timeout=False, timeout=15)
        self.assertEqual(len(self.disp_base.get_feat_preload()), 1)

        self.log_preload()
        self.log.info("del local feat, state must not change")
        del self.disp_base.features["preload-dispvm-max"]
        await asyncio.sleep(5)
        self.assertEqual(len(self.disp_base.get_feat_preload()), 1)

        self.log_preload()
        self.log.info("set local feat and del global feat, state must change")
        self.disp_base.features["preload-dispvm-max"] = str(preload_max)
        del self.adminvm.features["preload-dispvm-max"]
        await self.wait_preload(preload_max)

        self.log_preload()
        self.log.info("del local feat and set global feat, state must change")
        preload_max -= 1
        preload_remove = self.app.default_dispvm.get_feat_preload()
        self.disp_base.features["preload-dispvm-max"] = ""
        self.wait_for_dispvm_destroy(preload_remove)
        self.adminvm.features["preload-dispvm-max"] = str(preload_max)
        await self.wait_preload(preload_max)
        self.assertEqual(len(self.disp_base.get_feat_preload()), preload_max)

        self.log_preload()
        self.log.info("switch global dispvm, state must change")
        self.app.default_dispvm = self.disp_base_alt
        await self.wait_preload(preload_max, appvm=self.disp_base_alt)

        self.log_preload()
        self.log.info("set local feat, state must not change")
        preload_max += 1
        self.disp_base.features["preload-dispvm-max"] = str(preload_max)
        await self.wait_preload(preload_max)

        self.log_preload()
        self.log.info("switch back global dispvm, state must change")
        preload_remove = self.app.default_dispvm.get_feat_preload()
        self.app.default_dispvm = self.disp_base
        self.wait_for_dispvm_destroy(preload_remove)
        await self.wait_preload(preload_max)

        self.log_preload()
        self.log.info("unset global dispvm, state must change")
        preload_remove = self.app.default_dispvm.get_feat_preload()
        self.app.default_dispvm = None
        self.wait_for_dispvm_destroy(preload_remove)

        self.log_preload()
        self.log.info("end")

    def test_019_preload_discard_outdated_volumes(self):
        """Discard preload if volumes are outdated compared to its templates."""
        self.loop.run_until_complete(
            self._test_019_preload_discard_outdated_volumes()
        )

    async def _test_019_preload_discard_outdated_volumes(self):
        self.log.info("start")
        self.log_preload()
        preload_max = 1

        self.disp_base.features["preload-dispvm-max"] = str(preload_max)
        for qube in [self.disp_base, self.disp_base.template]:
            self.log.info(
                "discard because of outdated volume originating from %s",
                qube.name,
            )
            await self.wait_preload(preload_max)
            old_preload = self.disp_base.get_feat_preload()
            await qube.start()
            # If services are still starting, it may delay shutdown longer than
            # the default timeout. Because we can't just kill default
            # templates, wait gracefully for system services to have started.
            await qube.run_service_for_stdio("qubes.WaitForRunningSystem")
            self.log.info("shutdown '%s'", qube.name)
            await qube.shutdown(wait=True)
            await self.wait_preload(preload_max)
            preload_dispvm = self.disp_base.get_feat_preload()
            self.assertTrue(
                set(old_preload).isdisjoint(preload_dispvm),
                f"old_preload={old_preload} preload_dispvm={preload_dispvm}",
            )

        self.log_preload()
        self.log.info("end")

    def test_020_preload_discard_outdated_volume_size(self):
        """Discard preload if private size differs with disposable template."""
        self.loop.run_until_complete(
            self._test_020_preload_discard_outdated_volume_size()
        )

    async def _test_020_preload_discard_outdated_volume_size(self):
        self.log.info("start")
        self.log_preload()
        preload_max = 1
        self.disp_base.features["preload-dispvm-max"] = str(preload_max)
        await self.wait_preload(preload_max)
        preload_dispvm = self.disp_base.get_feat_preload()
        old_size = self.disp_base.volume_config["private"]["size"]
        size = int(old_size) + 512
        await self.disp_base.storage.resize("private", size)
        self.app.save()
        dispvm = await asyncio.wait_for(
            qubes.vm.dispvm.DispVM.from_appvm(self.disp_base), 30
        )
        self.assertNotIn(dispvm.name, preload_dispvm)
        await dispvm.cleanup()
        self.log.info("end")

    def test_021_preload_discard_outdated_setting(self):
        """Discard preload if properties differ with the disposable template."""
        self.loop.run_until_complete(
            self._test_021_preload_discard_outdated_setting()
        )

    async def _test_021_preload_discard_outdated_setting(self):
        self.log.info("start")
        self.log_preload()
        preload_max = 1
        self.disp_base.features["preload-dispvm-max"] = str(preload_max)
        await self.wait_preload(preload_max)
        preload_dispvm = self.disp_base.get_feat_preload()
        self.disp_base.netvm = None
        dispvm = await asyncio.wait_for(
            qubes.vm.dispvm.DispVM.from_appvm(self.disp_base), 30
        )
        self.assertNotIn(dispvm.name, preload_dispvm)
        await dispvm.cleanup()
        await self.wait_preload(preload_max)
        self.log.info("end")

    def test_022_preload_switch_netvm(self):
        """Test using a preloaded disposable that had its netvm switched."""
        self.loop.run_until_complete(self._test_022_preload_switch_netvm())

    async def _test_022_preload_switch_netvm(self):
        self.log.info("start")
        netvm, netvm_alt = [
            self.app.add_new_vm(
                qubes.vm.appvm.AppVM,
                name=self.make_vm_name(name),
                label="red",
                provides_network=True,
                netvm=None,
            )
            for name in ("netvm", "netvm-alt")
        ]
        for qube in (netvm, netvm_alt):
            await qube.create_on_disk()
        await asyncio.gather(self.start_vm(netvm), self.start_vm(netvm_alt))
        self.disp_base.netvm = netvm
        preload_max = 1
        self.disp_base.features["preload-dispvm-max"] = str(preload_max)
        await self.wait_preload(preload_max)
        preload_dispvm = self.disp_base.get_feat_preload()
        dispvm = self.app.domains[preload_dispvm[0]]
        self.assertTrue(dispvm.is_paused())

        self.log.info("switch netvm of the paused preloaded disposable")
        # The disposable template must follow afterwards, else the preloaded
        # disposable is outdated and discarded instead of being used.
        dispvm.netvm = netvm_alt
        self.disp_base.netvm = netvm_alt
        self.assertEqual(
            dispvm.features.get("deferred-netvm-original"), netvm.name
        )
        dispvm.add_handler("property-pre-set:netvm", self._test_event_handler)

        self.log.info("use the preloaded disposable")
        used = await asyncio.wait_for(
            qubes.vm.dispvm.DispVM.from_appvm(self.disp_base), 30
        )
        self.assertIn(used.name, preload_dispvm)
        self.assertEqual(used.netvm, netvm_alt)
        self.assertIsNone(used.features.get("deferred-netvm-original"))
        # The unpause event and the use of the preload both try to apply the
        # deferred netvm, but it must be applied only once.
        self.assertEqual(
            self._test_event_was_handled(used.name, "property-pre-set:netvm"), 1
        )
        # qubes.WaitForNetworkUplink returns at once if the guest has no
        # interface yet, so wait for the route instead of reading it once.
        gateway = netvm_alt.gateway
        stdout, _ = await asyncio.wait_for(
            used.run_for_stdio(
                "for i in $(seq 10); do ip -4 route show default | "
                f"grep -q '^default via {gateway} ' && break; sleep 1; done; "
                "ip -4 route show default | cut -d' ' -f3",
                user="root",
            ),
            30,
        )
        self.assertEqual(stdout.decode().split(), [str(gateway)])
        await used.cleanup()
        self.log.info("end")


def create_testcases_for_templates():
    return qubes.tests.create_testcases_for_templates(
        "TC_20_DispVM",
        TC_20_DispVMMixin,
        qubes.tests.SystemTestCase,
        module=sys.modules[__name__],
    )


def load_tests(loader, tests, _pattern):
    tests.addTests(loader.loadTestsFromNames(create_testcases_for_templates()))
    return tests


qubes.tests.maybe_create_testcases_on_import(create_testcases_for_templates)
