#
# The Qubes OS Project, http://www.qubes-os.org
#
# Copyright (C) 2021 Rusty Bird <rustybird@net-c.com>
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

import os
import sys
import types
import unittest
import unittest.mock
from collections.abc import Callable, Iterator

import qubes.tests
import qubes.tests.extra


class TC_00_SelfTest(qubes.tests.QubesTestCase):
    @qubes.tests.never_awaited.ignore()
    def test_000_ignore_never_awaited(self):
        intentionally_never_awaited()

    @unittest.expectedFailure
    def test_001_raise_never_awaited_by_default(self):
        intentionally_never_awaited()


async def intentionally_never_awaited():
    pass


class _FakeEntryPoint:
    """An entry point stand-in whose load returns func, or raises it if it is an
    exception.
    """

    def __init__(
        self, name: str, func: Callable[[], object] | Exception
    ) -> None:
        self.name = name
        self._func = func

    def load(self) -> object:
        """Return the stored value, or raise it if it is an exception."""
        if isinstance(self._func, Exception):
            raise self._func
        return self._func


def _fake_test_module(name: str) -> types.ModuleType:
    """Return a module called name that holds one passing test class,
    TC_00_Direct.
    """
    module = types.ModuleType(name)

    class TC_00_Direct(unittest.TestCase):
        def test_000(self) -> None:
            pass

    TC_00_Direct.__module__ = name
    TC_00_Direct.__qualname__ = "TC_00_Direct"
    setattr(module, "TC_00_Direct", TC_00_Direct)
    return module


class TC_10_ExtraTests(qubes.tests.QubesTestCase):
    """Tests for listing the extra tests registered by other packages."""

    def setUp(self) -> None:
        """Register fake extra test entry points, one of which fails to load,
        and two fake templates.
        """
        super().setUp()
        self.mod_a = _fake_test_module("fake_extra_a")
        self.mod_b = _fake_test_module("fake_extra_b")
        groups = {
            "qubes.tests.extra": [
                _FakeEntryPoint("a", lambda: [self.mod_a.TC_00_Direct]),
                _FakeEntryPoint("b", lambda: [self.mod_b.TC_00_Direct]),
                _FakeEntryPoint("broken", ImportError("no such module")),
            ],
            "qubes.tests.extra.for_template": [
                _FakeEntryPoint("a", lambda: [self.mod_a.TC_00_Direct]),
            ],
        }
        for patch in (
            unittest.mock.patch.dict(
                sys.modules,
                {"fake_extra_a": self.mod_a, "fake_extra_b": self.mod_b},
            ),
            unittest.mock.patch(
                "importlib.metadata.entry_points",
                lambda group: groups[group],
            ),
            unittest.mock.patch(
                "qubes.tests.list_templates", lambda: ("fedora-42", "debian-13")
            ),
            unittest.mock.patch.dict(os.environ),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def test_000_list_extra_tests(self) -> None:
        """list_extra_tests gives unique names, per-template classes and a
        failing test for an entry point that does not load"""
        tests = dict(qubes.tests.extra.list_extra_tests())
        self.assertEqual(
            sorted(tests),
            [
                "ExtraLoadFailure_broken",
                "fake_extra_a.TC_00_Direct",
                "fake_extra_a.TC_00_Direct_debian-13",
                "fake_extra_a.TC_00_Direct_fedora-42",
                "fake_extra_b.TC_00_Direct",
            ],
        )
        self.assertEqual(
            getattr(tests["fake_extra_a.TC_00_Direct_fedora-42"], "template"),
            "fedora-42",
        )
        result = unittest.TestResult()
        tests["ExtraLoadFailure_broken"]("test_load").run(result)
        self.assertEqual(len(result.errors), 1)

    def test_001_list_extra_tests_include_exclude(self) -> None:
        """QUBES_TEST_EXTRA_INCLUDE/EXCLUDE filter entry points by name"""
        os.environ["QUBES_TEST_EXTRA_INCLUDE"] = "a broken"
        os.environ["QUBES_TEST_EXTRA_EXCLUDE"] = "broken"
        self.assertEqual(
            sorted(name for name, _ in qubes.tests.extra.list_extra_tests()),
            [
                "fake_extra_a.TC_00_Direct",
                "fake_extra_a.TC_00_Direct_debian-13",
                "fake_extra_a.TC_00_Direct_fedora-42",
            ],
        )

    def test_002_load_tests(self) -> None:
        """Test that load_tests() loads the extra tests and template copies"""
        suite = qubes.tests.extra.load_tests(
            unittest.TestLoader(), unittest.TestSuite(), None
        )
        self.assertEqual(
            sorted(_test_ids(suite)),
            [
                "fake_extra_a.TC_00_Direct.test_000",
                "fake_extra_a.TC_00_Direct_debian-13.test_000",
                "fake_extra_a.TC_00_Direct_fedora-42.test_000",
                "fake_extra_b.TC_00_Direct.test_000",
                "qubes.tests.extra.ExtraLoadFailure.broken",
            ],
        )


def _test_ids(suite: unittest.TestSuite) -> Iterator[str]:
    """Yield the ids of the tests in suite, through nested suites."""
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from _test_ids(test)
        else:
            yield test.id()
