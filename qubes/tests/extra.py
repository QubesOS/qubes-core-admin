#
# The Qubes OS Project, https://www.qubes-os.org/
#
# Copyright (C) 2016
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
import sys
import unittest
from collections.abc import Iterator
from typing import NoReturn

import importlib.metadata

import qubes.tests
import qubes.vm.appvm
from qubes.tests import QubesTestCase


class ProcessWrapper(object):
    def __init__(self, proc, loop=None):
        self._proc = proc
        self._loop = loop or asyncio.get_event_loop()

    def __getattr__(self, item):
        return getattr(self._proc, item)

    def __setattr__(self, key, value):
        if key.startswith("_"):
            return super(ProcessWrapper, self).__setattr__(key, value)
        return setattr(self._proc, key, value)

    def communicate(self, input=None, timeout=None):
        if self._proc.stdin is not None and input is None:
            input = b""
        if timeout is not None:
            try:
                return self._loop.run_until_complete(
                    asyncio.wait_for(
                        self._proc.communicate(input),
                        timeout=timeout,
                    )
                )
            except asyncio.TimeoutError:
                raise subprocess.TimeoutExpired(None, timeout)
        return self._loop.run_until_complete(self._proc.communicate(input))

    def wait(self):
        return self._loop.run_until_complete(self._proc.wait())


class VMWrapper(object):
    """Wrap VM object to provide stable API for basic operations"""

    def __init__(self, vm, loop=None):
        self._vm = vm
        self._loop = loop or asyncio.get_event_loop()

    def __getattr__(self, item):
        return getattr(self._vm, item)

    def __setattr__(self, key, value):
        if key.startswith("_"):
            return super(VMWrapper, self).__setattr__(key, value)
        if key == "virt_mode" and value == "hvm":
            qubes.tests.SystemTestCase.set_hvm(self._vm)
        return setattr(self._vm, key, value)

    def __str__(self):
        return str(self._vm)

    def __eq__(self, other):
        return self._vm == other

    def __hash__(self):
        return hash(self._vm)

    def start(self, start_guid=True):
        return self._loop.run_until_complete(
            self._vm.start(start_guid=start_guid)
        )

    def shutdown(self):
        return self._loop.run_until_complete(self._vm.shutdown())

    def run(
        self,
        command,
        wait=False,
        user=None,
        passio_popen=False,
        passio_stderr=False,
        gui=False,
        **kwargs,
    ):
        if gui:
            try:
                self._loop.run_until_complete(
                    self._vm.run_service_for_stdio(
                        "qubes.WaitForSession", user=user
                    )
                )
            except subprocess.CalledProcessError as err:
                return err.returncode
        if wait:
            try:
                self._loop.run_until_complete(
                    self._vm.run_for_stdio(command, user=user)
                )
            except subprocess.CalledProcessError as err:
                return err.returncode
            return 0
        elif passio_popen:
            p = self._loop.run_until_complete(
                self._vm.run(
                    command,
                    user=user,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE if passio_stderr else None,
                )
            )
            return ProcessWrapper(p, self._loop)
        else:
            asyncio.ensure_future(
                self._vm.run_for_stdio(command, user=user), loop=self._loop
            )

    def run_service(
        self,
        service,
        wait=True,
        input=None,
        user=None,
        passio_popen=False,
        passio_stderr=False,
        **kwargs,
    ):
        if wait:
            try:
                if isinstance(input, str):
                    input = input.encode()
                self._loop.run_until_complete(
                    self._vm.run_service_for_stdio(
                        service, input=input, user=user
                    )
                )
            except subprocess.CalledProcessError as err:
                return err.returncode
            return 0
        elif passio_popen:
            p = self._loop.run_until_complete(
                self._vm.run_service(
                    service,
                    user=user,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE if passio_stderr else None,
                )
            )
            return ProcessWrapper(p, self._loop)


class ExtraTestCase(qubes.tests.SystemTestCase):

    template = None

    def setUp(self):
        super(ExtraTestCase, self).setUp()
        self.test_policy_created = False
        self.init_default_template(self.template)
        if self.template is not None:
            # also use this template for DispVMs
            dispvm_base = self.app.add_new_vm(
                "AppVM",
                name=self.make_vm_name("dvm"),
                template=self.template,
                label="red",
                template_for_dispvms=True,
            )
            self.loop.run_until_complete(dispvm_base.create_on_disk())
            self.app.default_dispvm = dispvm_base

    def tearDown(self):
        self.app.default_dispvm = None
        super(ExtraTestCase, self).tearDown()

    def create_vms(self, names):
        """
        Create AppVMs for the duration of the test. Will be automatically
        removed after completing the test.
        :param names: list of VM names to create (each of them will be
        prefixed with some test specific string)
        :return: list of created VM objects
        """
        if self.template:
            template = self.app.domains[self.template]
        else:
            template = self.app.default_template
        for vmname in names:
            vm = self.app.add_new_vm(
                qubes.vm.appvm.AppVM,
                name=self.make_vm_name(vmname),
                template=template,
                label="red",
            )
            self.loop.run_until_complete(vm.create_on_disk())
        self.app.save()

        # get objects after reload
        vms = []
        for vmname in names:
            vms.append(
                VMWrapper(
                    self.app.domains[self.make_vm_name(vmname)], loop=self.loop
                )
            )
        return vms

    def enable_network(self):
        """
        Enable access to the network. Must be called before creating VMs.
        """
        self.init_networking()

    def qrexec_policy(
        self, service, source, destination, allow=True, target=None
    ):
        """
        Allow qrexec calls for duration of the test
        :param service: service name
        :param source: source VM name
        :param destination: destination VM name
        :param allow: whether allow the call
        :param target: redirect call to this target
        :return:
        """

        # create policy file at the first function call, and then append rules
        # to the same file
        # abort if policy exists before the test starts
        if not self.test_policy_created:
            open_mode = "x"
        else:
            open_mode = "a"
        with open("/etc/qubes/policy.d/10-test.policy", open_mode) as policy:
            rule = (
                f"{service} * {source} {destination} "
                f"{'allow' if allow else 'deny'}"
                f"{' target=' + target if target else ''}\n"
            )
            policy.write(rule)
        if not self.test_policy_created:
            self.test_policy_created = True
            self.addCleanup(os.unlink, "/etc/qubes/policy.d/10-test.policy")


def _extra_entry_points() -> (
    Iterator[tuple[importlib.metadata.EntryPoint, bool]]
):
    """Yield (entry point, for_template) for each extra tests entry point
    that QUBES_TEST_EXTRA_INCLUDE and QUBES_TEST_EXTRA_EXCLUDE let through"""
    include_list = None
    if "QUBES_TEST_EXTRA_INCLUDE" in os.environ:
        include_list = os.environ["QUBES_TEST_EXTRA_INCLUDE"].split()
    exclude_list = []
    if "QUBES_TEST_EXTRA_EXCLUDE" in os.environ:
        exclude_list = os.environ["QUBES_TEST_EXTRA_EXCLUDE"].split()

    for group, for_template in (
        ("qubes.tests.extra", False),
        ("qubes.tests.extra.for_template", True),
    ):
        for entry in importlib.metadata.entry_points(group=group):
            if include_list is not None and entry.name not in include_list:
                continue
            if entry.name in exclude_list:
                continue
            yield entry, for_template


def _entry_test_classes(
    entry: importlib.metadata.EntryPoint, for_template: bool
) -> Iterator[type]:
    """Yield the test classes of an entry point.

    If for_template is set, yield a copy of each class per template.
    """
    for test_case in entry.load()():
        if not for_template:
            yield test_case
            continue
        module = sys.modules[test_case.__module__]
        list(
            qubes.tests.create_testcases_for_templates(
                test_case.__name__, test_case, module=module
            )
        )
        for template in qubes.tests.list_templates():
            yield getattr(module, test_case.__name__ + "_" + template)


def _load_failure_name(for_template: bool) -> str:
    """Return the class name prefix for an extra test entry point that fails to
    load.
    """
    if for_template:
        return "ExtraForTemplateLoadFailure"
    return "ExtraLoadFailure"


def _load_failure(name: str, method_name: str, err: BaseException) -> type:
    """Return a test class called name whose method_name test raises err."""

    def test(self: QubesTestCase, err: BaseException = err) -> NoReturn:
        # pylint: disable=unused-argument
        raise err

    return type(name, (qubes.tests.QubesTestCase,), {method_name: test})


def list_extra_tests() -> Iterator[tuple[str, type]]:
    """Yield (unique name, class) for each extra test class, for pytest.

    For an entry point that fails to load, yield a class with one test
    that fails with the error.
    """
    for entry, for_template in _extra_entry_points():
        try:
            for test_case in _entry_test_classes(entry, for_template):
                yield (
                    "{}.{}".format(test_case.__module__, test_case.__name__),
                    test_case,
                )
        except Exception as err:  # pylint: disable=broad-except
            name = _load_failure_name(for_template) + "_" + entry.name
            yield name, _load_failure(name, "test_load", err)


def load_tests(  # pylint: disable=unused-argument
    loader: unittest.TestLoader,
    tests: unittest.TestSuite,
    pattern: str | None,
) -> unittest.TestSuite:
    for entry, for_template in _extra_entry_points():
        try:
            for test_case in _entry_test_classes(entry, for_template):
                tests.addTests(
                    loader.loadTestsFromNames(
                        [
                            "{}.{}".format(
                                test_case.__module__, test_case.__name__
                            )
                        ]
                    )
                )
        except Exception as err:  # pylint: disable=broad-except
            name = _load_failure_name(for_template)
            tests.addTest(_load_failure(name, entry.name, err)(entry.name))

    return tests
