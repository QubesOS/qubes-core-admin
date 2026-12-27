#
# The Qubes OS Project, https://www.qubes-os.org/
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

"""pytest setup for the Qubes test suite."""

import datetime
import logging
import os
import pathlib
import signal
import threading
import types
from collections.abc import Generator, Iterator

import pytest

import qubes.api.admin
import qubes.tests
import qubes.tests.plugin

# Make the integration test modules create their per-template classes on
# import. Only in dom0: listing the templates needs qubes.xml.
if qubes.tests.in_dom0:
    os.environ.setdefault("QUBES_TEST_LOAD_ALL", "1")

_orig_record_factory = logging.getLogRecordFactory()


def _eager_record_factory(*args: object, **kwargs: object) -> logging.LogRecord:
    """Build a log record with its message and any exception already formatted
    to text, and no arguments.

    pytest keeps log records past the test, and the arguments would keep its
    qubes alive.
    """
    # pytest keeps records (and the VMs in their args) past cleanup_gc()
    record = _orig_record_factory(*args, **kwargs)
    record.msg = record.getMessage()
    record.args = None
    if record.exc_info:
        record.exc_text = logging.Formatter().formatException(record.exc_info)
        record.exc_info = None
    return record


logging.setLogRecordFactory(_eager_record_factory)


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    """Refuse to run the tests that need qubesd stopped while it runs, unless
    QUBES_TEST_ALLOW_RUNNING_ALONG_QUBESD is set.
    """
    if os.environ.get("QUBES_TEST_ALLOW_RUNNING_ALONG_QUBESD"):
        return
    if config.getoption("collectonly"):
        return
    if not os.path.exists(qubes.api.admin.QubesAdminAPI.SOCKNAME):
        return
    for item in items:
        cls = getattr(item, "cls", None)
        if (
            cls is not None and issubclass(cls, qubes.tests.SystemTestCase)
        ) or "private_qubesd" in getattr(item, "fixturenames", ()):
            raise pytest.UsageError(
                "refusing to run system tests until qubesd is disabled"
                " (or set QUBES_TEST_ALLOW_RUNNING_ALONG_QUBESD=1, which is"
                " DANGEROUS and WILL RESULT IN INCONSISTENT SYSTEM STATE)"
            )


class _ExtraModule(pytest.Module):
    """qubes/tests/extra.py, plus the tests registered by other packages"""

    def collect(self) -> Iterator[pytest.Item | pytest.Collector]:
        """Yield the tests of extra.py, then the extra test classes registered
        by other packages.
        """
        yield from super().collect()
        import qubes.tests.extra  # pylint: disable=import-outside-toplevel

        for name, cls in qubes.tests.extra.list_extra_tests():
            # pytest looks the class up by name in the module
            setattr(self.obj, name, cls)
            items = self.ihook.pytest_pycollect_makeitem(
                collector=self, name=name, obj=cls
            )
            # a node, a list of nodes or None
            if isinstance(items, list):
                yield from items
            elif items is not None:
                yield items


def pytest_ignore_collect(
    collection_path: pathlib.Path, config: pytest.Config
) -> bool | None:
    """Outside dom0, do not import the integration tests and the extra tests:
    they need dom0 and its packages."""
    # pylint: disable=unused-argument
    tests_dir = pathlib.Path(__file__).parent
    if not qubes.tests.in_dom0 and collection_path in (
        tests_dir / "integ",
        tests_dir / "extra.py",
    ):
        return True
    return None


@pytest.hookimpl(tryfirst=True)
def pytest_pycollect_makemodule(
    module_path: pathlib.Path, parent: pytest.Collector
) -> pytest.Module | None:
    """Collect qubes/tests/extra.py together with the extra tests of other
    packages.
    """
    if module_path == pathlib.Path(__file__).with_name("extra.py"):
        return _ExtraModule.from_parent(parent, path=module_path)
    return None


def _utcnow() -> str:
    """Return the current UTC time in ISO format, without a time zone."""
    return (
        datetime.datetime.now(datetime.timezone.utc)
        .replace(tzinfo=None)
        .isoformat()
    )


# TODO: remove, with the code that reads these in openQA's convert_junit.py,
# once openQA uses pytest's own classname and no per-test timestamp
# (QubesOS/qubes-issues#9898)
@pytest.hookimpl(tryfirst=True)
def pytest_runtest_protocol(
    item: pytest.Item, nextitem: pytest.Item | None
) -> None:
    """Record the start time and the dotted classname of the test, which nose2
    wrote in the JUnit XML.

    openQA's split_logs.py uses the start time to cut the logs per test, and
    convert_junit.py names each result after the classname. pytest builds its
    classname from the file path, so without this the extra tests would all be
    named after extra.py.

    pytest writes them as properties of the testcase in the JUnit XML, and
    convert_junit.py turns them into attributes.
    """
    # pylint: disable=unused-argument
    attributes = {"timestamp": _utcnow()}
    cls = getattr(item, "cls", None)
    if cls is not None:
        attributes["classname"] = "{}.{}".format(cls.__module__, cls.__name__)
    params = getattr(getattr(item, "callspec", None), "params", {})
    if cls is not None and "template" in params:
        # like the per-template classes of the unittest-based tests:
        # TC_00_Foo_<template>.test_000_bar, TC_00_Foo for dom0
        # not a str: None for dom0, or no templates at all
        if isinstance(params["template"], str):
            attributes["classname"] += "_" + params["template"]
        if set(params) == {"template"} and isinstance(item, pytest.Function):
            attributes["name"] = item.originalname
    item.user_properties.extend(attributes.items())


@pytest.hookimpl(trylast=True)
def pytest_configure(config: pytest.Config) -> None:
    """Load the native test plugin, and register the Ctrl-C handling for the
    run.
    """
    # imported above: import_plugin() would warn it cannot rewrite its
    # asserts
    config.pluginmanager.register(qubes.tests.plugin, "qubes.tests.plugin")
    # loaded late with --pyargs: pytest_addoption/sessionstart are not called
    if (
        threading.current_thread() is threading.main_thread()
        and signal.getsignal(signal.SIGINT) is signal.default_int_handler
    ):
        config.pluginmanager.register(
            _StopOnInterrupt(config), "qubes-stop-on-interrupt"
        )


class _StopOnInterrupt:
    """Stop the run cleanly on Ctrl-C.

    The first Ctrl-C lets the current test and its cleanup finish, then stops
    the run. The second one interrupts the test.
    """

    def __init__(self, config: pytest.Config) -> None:
        self.config = config
        self.interrupted = False
        signal.signal(signal.SIGINT, self.handler)

    def handler(self, signum: int, frame: types.FrameType | None) -> None:
        # pylint: disable=unused-argument
        """Ask the run to stop after the current test, and let a second signal
        interrupt it.
        """
        signal.signal(signal.SIGINT, signal.default_int_handler)
        self.interrupted = True
        reporter = self.config.pluginmanager.get_plugin("terminalreporter")
        if reporter is not None:
            reporter.write_line(
                "Ctrl-C: stopping after the current test;"
                " press Ctrl-C again to interrupt it",
                yellow=True,
            )

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_protocol(
        self, item: pytest.Item, nextitem: pytest.Item | None
    ) -> Generator[None, object, None]:
        """Stop the session after the test if a signal was received."""
        # pylint: disable=unused-argument
        yield
        if self.interrupted:
            item.session.shouldstop = "interrupted (Ctrl-C)"

    def pytest_unconfigure(self, config: pytest.Config) -> None:
        # pylint: disable=unused-argument
        """Put back the default handlers of the signals at the end of the
        run.
        """
        if signal.getsignal(signal.SIGINT) == self.handler:
            signal.signal(signal.SIGINT, signal.default_int_handler)
