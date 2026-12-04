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

import pytest
from _pytest.junitxml import xml_key

import qubes.api.admin
import qubes.tests

# Make the integration test modules create their per-template classes on
# import. Only in dom0: listing the templates needs qubes.xml.
if qubes.tests.in_dom0:
    os.environ.setdefault("QUBES_TEST_LOAD_ALL", "1")

_orig_record_factory = logging.getLogRecordFactory()


def _eager_record_factory(*args, **kwargs):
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


def pytest_collection_modifyitems(config, items):
    """Refuse to run system tests while qubesd runs, unless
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
        if cls is not None and issubclass(cls, qubes.tests.SystemTestCase):
            raise pytest.UsageError(
                "refusing to run system tests until qubesd is disabled"
                " (or set QUBES_TEST_ALLOW_RUNNING_ALONG_QUBESD=1, which is"
                " DANGEROUS and WILL RESULT IN INCONSISTENT SYSTEM STATE)"
            )


class _ExtraModule(pytest.Module):
    """qubes/tests/extra.py, plus the tests registered by other packages"""

    def collect(self):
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


def pytest_ignore_collect(collection_path, config):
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
def pytest_pycollect_makemodule(module_path, parent):
    """Collect qubes/tests/extra.py together with the extra tests of other
    packages.
    """
    if module_path == pathlib.Path(__file__).with_name("extra.py"):
        return _ExtraModule.from_parent(parent, path=module_path)
    return None


def _utcnow():
    """Return the current UTC time in ISO format, without a time zone."""
    return (
        datetime.datetime.now(datetime.timezone.utc)
        .replace(tzinfo=None)
        .isoformat()
    )


# TODO: remove, with the code that reads these in openQA's convert_junit.py,
# once openQA uses pytest's own classname and no per-test timestamp
# (QubesOS/qubes-issues#9898)
class _JunitAttributes:
    """Give each JUnit testcase the dotted classname and start time that
    nose2 wrote.

    openQA's convert_junit.py names each result after the classname and
    prints the timestamp. pytest builds its classname from the file path, so
    without this the extra tests would all be named after extra.py.

    pytest writes two testcases for a test that fails and then errors in
    teardown, so both get them.
    """

    def __init__(self, xml):
        self.xml = xml
        self.attributes = {}
        self.orig_node_reporter = xml.node_reporter
        xml.node_reporter = self.node_reporter

    def node_reporter(self, report):
        """Return the JUnit reporter for report, with the attributes recorded
        for its test added.

        xunit2 drops unknown testcase attributes, so the timestamp goes in a
        property there.
        """
        reporter = self.orig_node_reporter(report)
        nodeid = getattr(report, "nodeid", report)
        for name, value in self.attributes.get(nodeid, {}).items():
            if name == "timestamp" and self.xml.family != "xunit1":
                # xunit2 drops unknown testcase attributes
                if (name, value) not in reporter.properties:
                    reporter.add_property(name, value)
            else:
                reporter.add_attribute(name, value)
        return reporter

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_protocol(self, item, nextitem):
        """Record the start time and dotted classname to write for the test."""
        # pylint: disable=unused-argument
        attributes = {"timestamp": _utcnow()}
        cls = getattr(item, "cls", None)
        if cls is not None:
            attributes["classname"] = "{}.{}".format(
                cls.__module__, cls.__name__
            )
        self.attributes[item.nodeid] = attributes

    def pytest_runtest_logfinish(self, nodeid, location):
        """Forget the attributes recorded for the finished test."""
        # pylint: disable=unused-argument
        self.attributes.pop(nodeid, None)


@pytest.hookimpl(trylast=True)
def pytest_configure(config):
    """Register the JUnit attributes and the Ctrl-C handling for the run."""
    # loaded late with --pyargs: pytest_addoption/sessionstart are not called
    xml = config.stash.get(xml_key, None)
    if xml is not None:
        config.pluginmanager.register(
            _JunitAttributes(xml), "qubes-junit-attributes"
        )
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

    def __init__(self, config):
        self.config = config
        self.interrupted = False
        signal.signal(signal.SIGINT, self.handler)

    def handler(self, signum, frame):  # pylint: disable=unused-argument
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
    def pytest_runtest_protocol(self, item, nextitem):
        """Stop the session after the test if a signal was received."""
        # pylint: disable=unused-argument
        yield
        if self.interrupted:
            item.session.shouldstop = "interrupted (Ctrl-C)"

    def pytest_unconfigure(self, config):  # pylint: disable=unused-argument
        """Put back the default handlers of the signals at the end of the
        run.
        """
        if signal.getsignal(signal.SIGINT) == self.handler:
            signal.signal(signal.SIGINT, signal.default_int_handler)
