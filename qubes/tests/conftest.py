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
import importlib.util
import logging
import os
import pathlib
import signal
import socket
import struct
import subprocess
import threading
import types
from collections.abc import Callable, Generator, Iterator
from typing import Literal

import pytest

import qubes.api.admin
import qubes.api.internal
import qubes.api.misc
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


# how a test uses qubesd, see _qubesd_use()
_QubesdUse = Literal["private", "system"]


def _qubesd_use(item: pytest.Item) -> _QubesdUse | None:
    """Return how a test uses qubesd: "private" if it runs its own, "system" if
    it uses the system one through the Admin API, or None"""
    if qubes.tests.plugin.runs_own_qubesd(item):
        return "private"
    fixtures = getattr(item, "fixturenames", ())
    # make_vm alone too: without the qubesadmin plugin, admin_app (which it
    # uses) is not known
    if "admin_app" in fixtures or "make_vm" in fixtures:
        return "system"
    return None


def _qubesd_running() -> bool:
    """Whether the qubesd service runs. The socket file is not enough: it stays
    after qubesd crashes."""
    try:
        state = subprocess.run(
            ["systemctl", "is-active", "qubesd"],
            stdout=subprocess.PIPE,
            text=True,
            check=False,
        ).stdout.strip()
    except FileNotFoundError:
        return False
    # deactivating: a stop to wait for, not another qubesd
    return state in ("active", "activating", "reloading", "deactivating")


class _OtherQubesd(Exception):
    """A qubesd that pytest did not start listens on the qubesd sockets"""


def _free_qubesd_sockets() -> None:
    """Make sure no qubesd listens on the qubesd sockets, before a test runs
    its own qubesd.

    If the pytest process itself listens on the sockets, an earlier test ran
    its own qubesd and was interrupted before stopping it. Remove the socket
    files then.

    If another process listens on the sockets, raise _OtherQubesd: pytest
    cannot remove a qubesd started by another process.
    """
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        try:
            sock.connect(qubes.api.admin.QubesAdminAPI.SOCKNAME)
        except OSError:
            return
        cred = sock.getsockopt(
            socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")
        )
    if struct.unpack("3i", cred)[0] != os.getpid():
        raise _OtherQubesd()
    _remove_private_qubesd_sockets()


def _remove_private_qubesd_sockets() -> None:
    """Remove the sockets of the admin, internal and misc APIs.

    An interrupted test running its own qubesd leaves them, and the system
    qubesd would then fail to start.
    """
    # an interrupted SystemTestCase leaves its in-process qubesd listening
    # on them, which would make the system qubesd fail to start
    for api in (
        qubes.api.admin.QubesAdminAPI,
        qubes.api.internal.QubesInternalAPI,
        qubes.api.misc.QubesMiscAPI,
    ):
        try:
            os.unlink(api.SOCKNAME)
        except OSError:  # missing, or not root
            pass


# trylast: run after pytest has removed the tests excluded by -k, -m and
# --deselect, so that only the tests that will run are considered
@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    """Check and order the collected tests.

    Outside dom0, skip the tests that use the system qubesd.
    Stop the run with a usage error if a test uses both admin_app and
    private_qubesd, or if, in dom0, a test uses the system qubesd and
    python3-qubesadmin, which provides qubesadmin.tests.integ, is not installed.

    Put the tests using the system qubesd first, and record whether qubesd runs,
    so that it can be put back at the end.
    """
    uses: dict[pytest.Item, _QubesdUse | None] = {}
    for item in items:
        use = _qubesd_use(item)
        if use == "private" and "admin_app" in getattr(
            item, "fixturenames", ()
        ):
            raise pytest.UsageError(
                "{}: admin_app and private_qubesd cannot be used together".format(
                    item.nodeid
                )
            )
        if use == "system" and not qubes.tests.in_dom0:
            item.add_marker(pytest.mark.skip(reason="outside dom0"))
        elif use == "system" and not _admin_plugin:
            # in dom0, not a skip: the run would pass without running them
            raise pytest.UsageError(
                "{} needs qubesadmin.tests.integ (python3-qubesadmin)".format(
                    item.nodeid
                )
            )
        uses[item] = use
    if {"system", "private"} <= set(uses.values()):
        # tests using the system qubesd first: qubesd is then stopped once,
        # for the tests running their own
        items.sort(key=lambda item: uses[item] != "system")
    if qubes.tests.in_dom0 and not config.getoption("collectonly"):
        config.stash[_qubesd_state] = {
            "was_running": _qubesd_running(),
            "changed": False,
        }


def _module_exists(name: str) -> bool:
    """Return whether the module name can be found for import."""
    try:
        return importlib.util.find_spec(name) is not None
    except ModuleNotFoundError:  # a parent package is missing
        return False


# whether the qubesadmin.tests.integ plugin is loaded; set at configure
_admin_plugin = False


def _systemctl(action: str) -> None:
    """Run systemctl action on the qubesd service through sudo, without asking
    for a password.
    """
    # -n: fail instead of asking for a password; own process group: a Ctrl-C
    # meant for pytest does not interrupt it
    subprocess.run(
        ["sudo", "-n", "systemctl", action, "qubesd"],
        check=True,
        process_group=0,
    )


def _set_qubesd_state(use: _QubesdUse | None, state: dict[str, bool]) -> None:
    """Stop the system qubesd for a test running its own qubesd, and start it
    for a test using it. See _qubesd_state for state."""
    if use == "private":
        if _qubesd_running():
            _systemctl("stop")
        _free_qubesd_sockets()
    elif use == "system" and not _qubesd_running():
        _systemctl("start")


def _restore_qubesd_state(was_running: bool) -> None:
    """Have the system qubesd running again if it was, stopped if not"""
    # always: systemctl does nothing if it is so already, and waits for a
    # start or stop still going on
    if was_running:
        if not _qubesd_running():
            _remove_private_qubesd_sockets()
        _systemctl("start")
    else:
        _systemctl("stop")


# whether the system qubesd ran before the tests, and whether a test
# changed that; set at collection, in dom0
_qubesd_state = pytest.StashKey[dict[str, bool]]()


def _remove_leftovers() -> None:
    """Remove the libvirt domains and disks left by killed runs of tests
    running their own qubesd.

    Keep those of the qubes in the system qubes.xml. Creating qubes of the same
    names would fail otherwise.
    """
    if os.geteuid() != 0:
        return
    qubes.tests.remove_test_vm_leftovers(
        [qubes.tests.VMPREFIX, qubes.tests.CLSVMPREFIX],
        keep=qubes.tests.system_qube_names(),
    )


# a hook, not a fixture: it runs after the skip marks are checked, and before
# the fixtures of the test, which may use qubesd
def pytest_runtest_setup(item: pytest.Item) -> None:
    """Stop or start the system qubesd as the test needs"""
    state = item.config.stash.get(_qubesd_state, None)
    use = _qubesd_use(item)
    if state is None or use is None:
        return
    state["changed"] = True
    try:
        _set_qubesd_state(use, state)
    except subprocess.CalledProcessError as e:
        pytest.exit(
            "cannot {} qubesd: {}".format(
                "stop" if use == "private" else "start", e
            ),
            returncode=pytest.ExitCode.USAGE_ERROR,
        )
    except _OtherQubesd:
        state["other_qubesd"] = True
        pytest.exit(
            "a qubesd not started by systemd runs, stop it first",
            returncode=pytest.ExitCode.USAGE_ERROR,
        )
    if use == "system" and not state.get("leftovers_removed"):
        state["leftovers_removed"] = True
        _remove_leftovers()


# a wrapper: also when an interrupt stops the session fixtures teardown
@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_sessionfinish(
    session: pytest.Session,
) -> Generator[None, None, None]:
    """Put the system qubesd back as it was before the tests, also after an
    interrupt or pytest.exit()"""
    try:
        return (yield)
    finally:
        _restore_at_end(session)


def _restore_at_end(session: pytest.Session) -> None:
    """Put the system qubesd back as it was if a test changed it.

    Ctrl-C and SIGTERM are ignored meanwhile, so that qubesd is not left
    stopped.
    """
    state = session.config.stash.get(_qubesd_state, None)
    if state is None or not state["changed"]:
        return
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    if state.get("other_qubesd"):
        if reporter is not None:
            reporter.write_line(
                "another qubesd runs: start the system qubesd yourself",
                red=True,
            )
        return
    handlers = {}
    if threading.current_thread() is threading.main_thread():
        # a further Ctrl-C or SIGTERM would leave qubesd stopped
        for signum in (signal.SIGINT, signal.SIGTERM):
            handlers[signum] = signal.signal(signum, signal.SIG_IGN)
    try:
        _restore_qubesd_state(state["was_running"])
    except subprocess.CalledProcessError as e:
        if reporter is not None:
            reporter.write_line(
                "cannot put qubesd back as it was ({}), do it yourself".format(
                    e
                ),
                red=True,
            )
        if session.exitstatus == pytest.ExitCode.OK:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED
    finally:
        for signum, handler in handlers.items():
            signal.signal(signum, handler)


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
    """Load the native test plugin and the qubesadmin fixtures, and register
    the Ctrl-C and SIGTERM handling for the run.
    """
    global _admin_plugin
    # imported above: import_plugin() would warn it cannot rewrite its
    # asserts
    config.pluginmanager.register(qubes.tests.plugin, "qubes.tests.plugin")
    # admin_app, make_vm... for tests using the system qubesd
    _admin_plugin = _module_exists("qubesadmin.tests.integ")
    if _admin_plugin:
        config.pluginmanager.import_plugin("qubesadmin.tests.integ")
    # loaded late with --pyargs: pytest_addoption/sessionstart are not called
    if threading.current_thread() is threading.main_thread():
        signums = [
            signum
            for signum, default in _StopOnInterrupt.DEFAULTS.items()
            if signal.getsignal(signum) is default
        ]
        if signums:
            config.pluginmanager.register(
                _StopOnInterrupt(config, signums), "qubes-stop-on-interrupt"
            )


class _StopOnInterrupt:
    """Like unittest.signals.installHandler() in qubes.tests.run: the first
    Ctrl-C (or SIGTERM) lets the current test (and its cleanup) finish and
    then stops the run, the second one interrupts the test (its cleanup may
    not run)."""

    # the handlers when not installed
    DEFAULTS: dict[
        signal.Signals,
        Callable[[int, types.FrameType | None], object] | signal.Handlers,
    ] = {
        signal.SIGINT: signal.default_int_handler,
        signal.SIGTERM: signal.SIG_DFL,
    }

    def __init__(
        self, config: pytest.Config, signums: list[signal.Signals]
    ) -> None:
        self.config = config
        self.interrupted = False
        self.signums = signums
        for signum in signums:
            signal.signal(signum, self.handler)

    def handler(self, signum: int, frame: types.FrameType | None) -> None:
        # pylint: disable=unused-argument
        """Ask the run to stop after the current test, and let a second signal
        interrupt it.
        """
        # the second one raises KeyboardInterrupt
        signal.signal(signum, signal.default_int_handler)
        self.interrupted = True
        reporter = self.config.pluginmanager.get_plugin("terminalreporter")
        if reporter is not None:
            reporter.write_line(
                "{}: stopping after the current test; send it again to"
                " interrupt it".format(signal.Signals(signum).name),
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
            item.session.shouldstop = "interrupted"

    def pytest_unconfigure(self, config: pytest.Config) -> None:
        # pylint: disable=unused-argument
        """Put back the default handlers of the signals at the end of the
        run.
        """
        for signum in self.signums:
            if signal.getsignal(signum) in (
                self.handler,
                signal.default_int_handler,
            ):
                signal.signal(signum, self.DEFAULTS[signum])
