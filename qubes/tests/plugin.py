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

"""pytest support for native (not unittest-based) Qubes tests.

Loaded as a plugin by :file:`qubes/tests/conftest.py`:

- ``async def`` tests and fixtures run on one event loop for the whole
  session, shared with the unittest-based tests and with libvirt events
- each ``async def`` test, and the setup and teardown of each async
  fixture, has a timeout: 900 s by default. A test can set its own with
  ``@pytest.mark.async_timeout(seconds)``. ``QUBES_TEST_TIMEOUT_FACTOR``
  multiplies all timeouts, for slower machines
- async fixtures must use
  ``@pytest_asyncio.fixture(loop_scope="session")``
- a test that leaves tasks, loop callbacks, file descriptors or Qubes /
  libvirt objects behind fails in its teardown, and so does a coroutine
  that is never awaited or an unclosed file
- a test that takes a ``template`` argument runs once per template.
  ``@pytest.mark.include_dom0`` adds a run with ``template=None``. Keep
  such tests in classes: the JUnit XML names them ``<class>_<template>``
- ``private_qubesd`` runs a qubesd in the test process, on a copy of
  qubes.xml, like :py:class:`qubes.tests.SystemTestCase`
- ``service_procs`` stops the processes a test leaves running,
  ``create_local_file`` writes dom0 files removed after the test, and
  :py:func:`has_failed` tells a function-scoped fixture whether its test
  failed

Test classes keep the ``TC_*`` names of the unittest-based tests (openQA
reports them under those names) and set ``__test__ = True`` to be collected.
"""

import asyncio
import contextlib
import functools
import gc
import inspect
import io
import logging
import os
import shutil
import sys
import traceback
import unittest
import unittest.mock
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Generator,
    Iterator,
)
from typing import (
    TYPE_CHECKING,
    Any,
    NotRequired,
    Protocol,
    TypedDict,
    TypeVar,
    Union,
)

import pytest
import pytest_asyncio

import qubes
import qubes.api
import qubes.api.admin
import qubes.api.internal
import qubes.api.misc
import qubes.config
import qubes.exc
import qubes.tests
import qubes.vm
from qubes import PropertyHolder, Qubes
from qubes.vm.qubesvm import QubesVM
from qubes.vm.templatevm import TemplateVM

if TYPE_CHECKING:
    from qubesadmin.tests.integ import AsyncProcess

DEFAULT_TIMEOUT = 900
LIBVIRT_DRAIN_TIMEOUT = 30
CANCEL_TIMEOUT = 10

_loop: asyncio.AbstractEventLoop | None = None
# set at collection: some collected test runs a private qubesd
_needs_syslog = False
# leak check state of the running test, for the checks done at the end of
# the session (see _qubes_event_loop)
_current_state: "_LeakState | None" = None

_T = TypeVar("_T")


def _is_unittest(item: pytest.Item) -> bool:
    """Return whether item is a test method of a unittest.TestCase class."""
    cls = getattr(item, "cls", None)
    return cls is not None and issubclass(cls, unittest.TestCase)


def pytest_configure(config: pytest.Config) -> None:
    """Register the markers of the native tests."""
    for marker in (
        "async_timeout(seconds): timeout of an async def test",
        "include_dom0: also run a per-template test with template=None",
    ):
        config.addinivalue_line("markers", marker)


@pytest_asyncio.fixture(scope="session", loop_scope="session", autouse=True)
async def _qubes_event_loop() -> AsyncIterator[None]:
    """The session loop of pytest-asyncio, for every test: it is the current
    loop during the unittest-based tests too, and gets libvirt events"""
    global _loop
    _loop = asyncio.get_running_loop()
    if qubes.tests.in_dom0:
        if qubes.tests.libvirt_event_impl is None:
            qubes.tests.libvirt_event_impl = (
                qubes.tests.libvirtaio.virEventRegisterAsyncIOImpl(loop=_loop)
            )
        if _needs_syslog:
            # opened once for the whole run, not a leak of the first test
            qubes.tests.setup_syslog()
    yield
    # torn down in the teardown of the last test, before the loop is
    # closed: do the loop checks of that test here
    if _current_state is not None:
        _current_state["loop_problems"] = await _loop_checks_async(
            _current_state
        )


# what pytest_pycollect_makeitem returns
_MadeItems = (
    pytest.Item | pytest.Collector | list[pytest.Item | pytest.Collector] | None
)


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_pycollect_makeitem(
    collector: pytest.Module | pytest.Class, name: str, obj: object
) -> Generator[None, _MadeItems, _MadeItems]:
    """Add @pytest.mark.asyncio(loop_scope="session") to each async test
    function, so that test writers do not have to.

    pytest-asyncio only runs async tests that have this mark. The session loop
    is the one shared with the unittest-based tests and the libvirt events.
    The asyncio_mode = auto setting would do the same, but setup.cfg is not
    read when the tests run from the installed package (pytest --pyargs).

    A test function that already has an asyncio mark keeps it: if that mark
    uses another loop, pytest_collection_modifyitems stops the run. Marks on
    the class or the module are not checked.
    """
    if (
        name.startswith("test")
        and inspect.iscoroutinefunction(obj)
        and not any(m.name == "asyncio" for m in getattr(obj, "pytestmark", []))
    ):
        pytest.mark.asyncio(loop_scope="session")(obj)
    return (yield)


# a coroutine that is never awaited, or an unclosed file or socket, fails
# the test that left it (the unittest-based tests use never_awaited.py)
WARNINGS_AS_ERRORS = (
    "error:coroutine .* was never awaited:RuntimeWarning",
    "error::ResourceWarning",
    "error::pytest.PytestUnraisableExceptionWarning",
)


def runs_own_qubesd(item: pytest.Item) -> bool:
    """Return whether item runs its own qubesd: a SystemTestCase test, or a
    test using private_qubesd."""
    cls = getattr(item, "cls", None)
    if cls is not None and issubclass(cls, qubes.tests.SystemTestCase):
        return True
    return "private_qubesd" in getattr(item, "fixturenames", ())


# trylast: run after pytest has removed the tests excluded by -k, -m and
# --deselect, so that only the tests that will run are considered
@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Check and set up the collected native tests.

    Refuse an asyncio mark with another loop scope than the session, make a
    never-awaited coroutine, a ResourceWarning or an unraisable exception fail
    the test, and note whether a test runs its own qubesd: the syslog handler
    is then opened once for the whole run.
    """
    global _needs_syslog
    _needs_syslog = any(runs_own_qubesd(item) for item in items)
    for item in items:
        if _is_unittest(item):
            continue
        marker = item.get_closest_marker("asyncio")
        if marker is not None:
            scope = marker.kwargs.get("loop_scope") or marker.kwargs.get(
                "scope"
            )
            if scope != "session":
                raise pytest.UsageError(
                    "{}: Qubes tests run on the session event loop, use"
                    " @pytest.mark.asyncio(loop_scope='session') or no"
                    " asyncio mark".format(item.nodeid)
                )
        for spec in WARNINGS_AS_ERRORS:
            item.add_marker(pytest.mark.filterwarnings(spec))


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    """Run each test that takes template once per template, and for dom0 too if
    marked include_dom0.
    """
    if "template" not in metafunc.fixturenames:
        return
    templates = list(qubes.tests.list_templates())
    ids = list(templates)
    if metafunc.definition.get_closest_marker("include_dom0"):
        templates.insert(0, None)
        ids.insert(0, "dom0")
    # class scope: pytest orders the tests of a class by template
    metafunc.parametrize("template", templates, ids=ids, scope="class")


def _timeout_factor() -> float:
    """Return the factor all timeouts are multiplied by: the
    QUBES_TEST_TIMEOUT_FACTOR environment variable, 1 by default.
    """
    return float(os.environ.get("QUBES_TEST_TIMEOUT_FACTOR", 1))


def _default_timeout() -> float:
    """Return the timeout of async tests and fixtures: 900 seconds, times
    the timeout factor.
    """
    return DEFAULT_TIMEOUT * _timeout_factor()


def _timeout(item: pytest.Item) -> float:
    """Return the timeout of item: its async_timeout mark or the default,
    times the timeout factor.
    """
    marker = item.get_closest_marker("async_timeout")
    if marker is not None:
        return marker.args[0] * _timeout_factor()
    return _default_timeout()


async def _await_with_timeout(
    awaitable: Awaitable[_T], timeout: float, what: str
) -> _T:
    """Await awaitable, and fail with a note naming what timed out if it takes
    over timeout seconds.
    """
    try:
        async with asyncio.timeout(timeout):
            return await awaitable
    except TimeoutError as e:
        e.add_note("{} timed out after {}s".format(what, timeout))
        raise


def _fixture_with_timeout(
    func: Callable[..., Any], name: str, timeout: float
) -> Callable[..., object]:
    """Wrap an async fixture so that its setup and its teardown each time out
    after timeout seconds.
    """
    if inspect.isasyncgenfunction(func):

        @functools.wraps(func)
        async def gen_with_timeout(
            *args: object, **kwargs: object
        ) -> AsyncIterator[object]:
            agen = func(*args, **kwargs)
            value = await _await_with_timeout(
                agen.__anext__(), timeout, "setup of fixture " + name
            )
            yield value
            try:
                await _await_with_timeout(
                    agen.__anext__(), timeout, "teardown of fixture " + name
                )
            except StopAsyncIteration:
                pass
            else:
                raise RuntimeError("fixture {} yielded twice".format(name))

        return gen_with_timeout

    @functools.wraps(func)
    async def with_timeout(*args: object, **kwargs: object) -> object:
        return await _await_with_timeout(
            func(*args, **kwargs), timeout, "fixture " + name
        )

    return with_timeout


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_fixture_setup(
    fixturedef: pytest.FixtureDef[object], request: pytest.FixtureRequest
) -> Generator[None, object, object]:
    """Refuse async fixtures not on the session event loop, and give the others
    a timeout.
    """
    func = fixturedef.func
    if not (
        inspect.iscoroutinefunction(func) or inspect.isasyncgenfunction(func)
    ):
        return (yield)
    if fixturedef.argname == "_qubes_event_loop":
        # its teardown checks the loop, where its own timeout would show
        return (yield)
    loop_scope = (
        getattr(func, "_loop_scope", None)
        or request.config.getini("asyncio_default_fixture_loop_scope")
        or fixturedef.scope
    )
    if not getattr(func, "_force_asyncio_fixture", False) or (
        loop_scope != "session"
    ):
        raise pytest.UsageError(
            "async fixture {}: Qubes tests run on the session event loop, use"
            " @pytest_asyncio.fixture(loop_scope='session')".format(
                fixturedef.argname
            )
        )
    # pytest-asyncio, called next, runs whatever fixturedef.func is then
    # pytest declares func Final; swapped for this setup only
    fixturedef.func = _fixture_with_timeout(  # type: ignore[misc]
        func, fixturedef.argname, _default_timeout()
    )
    try:
        return (yield)
    finally:
        fixturedef.func = func  # type: ignore[misc]


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(
    item: pytest.Item,
) -> Generator[None, None, None]:
    """Run an async test with its timeout."""
    func = getattr(item, "obj", None)
    if not isinstance(item, pytest.Function) or not (
        inspect.iscoroutinefunction(func)
    ):
        return (yield)
    timeout = _timeout(item)

    @functools.wraps(func)
    async def with_timeout(*args: object, **kwargs: object) -> object:
        return await _await_with_timeout(func(*args, **kwargs), timeout, "test")

    item.obj = with_timeout
    try:
        return (yield)
    finally:
        item.obj = func


# whether the setup or the call of a test failed
_failed_key = pytest.StashKey[bool]()


def has_failed(request: pytest.FixtureRequest) -> bool:
    """Whether the test of a function-scoped fixture failed, for the cleanup of
    the fixture"""
    return request.node.stash.get(_failed_key, False)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    """Record whether the setup or call of a test failed, and wait for Enter
    after a failed native test if QUBES_TEST_WAIT_ON_FAIL is 1.
    """
    report = yield
    if call.when in ("setup", "call") and report.failed:
        item.stash[_failed_key] = True
    if (
        call.when == "call"
        and report.failed
        and os.environ.get("QUBES_TEST_WAIT_ON_FAIL", None) == "1"
        and not _is_unittest(item)
    ):
        _wait_on_fail(item, report)
    return report


# TODO: remove, with QUBES_TEST_WAIT_ON_FAIL, once no test uses
# SystemTestCase: "pytest --pdb -x" then does the same for every test. It
# cannot replace this before, because SystemTestCase removes the test qubes
# in an addCleanup() cleanup, which runs before the debugger starts
# (QubesOS/qubes-issues#9898)
def _wait_on_fail(item: pytest.Item, report: pytest.TestReport) -> None:
    """Print the failure and wait for Enter on the terminal before the cleanup,
    so the test qubes can be looked at.
    """
    # before the teardown, so the test VMs are still there
    capman = item.config.pluginmanager.getplugin("capturemanager")
    with capman.global_and_fixture_disabled():
        print("\nFAILED: {}\n{}".format(item.nodeid, report.longreprtext))
        try:
            with open("/dev/tty", encoding="utf-8") as tty:
                print("Press Enter to continue with the cleanup", flush=True)
                tty.readline()
        except OSError:
            print("QUBES_TEST_WAIT_ON_FAIL: no terminal, not waiting")


class _Patch(Protocol):
    """A started unittest.mock patch"""

    def start(self) -> object:
        """Apply the patch"""

    def stop(self) -> None:
        """Undo the patch"""


class PrivateQubesd:
    """qubesd in the test process, on a copy of qubes.xml, like SystemTestCase
    does for each test.

    Test VMs must be named with make_vm_name(). They are removed with their
    disks before and after the test.
    """

    def __init__(self, name: str) -> None:
        self.log = logging.getLogger(name)
        self._app: Qubes | None = None
        self._host_app: Qubes | None = None
        self.servers: list[asyncio.Server] | None = None
        self._patches: list[_Patch] = []

    @property
    def app(self) -> Qubes:
        """The app of the private qubesd, on the copy of qubes.xml"""
        assert self._app is not None, "qubesd not started"
        return self._app

    @property
    def host_app(self) -> Qubes:
        """The app of the system qubes.xml"""
        assert self._host_app is not None, "qubesd not started"
        return self._host_app

    @staticmethod
    def make_vm_name(name: str) -> str:
        """Return the test qube name for name, with the prefix the cleanup looks
        for.
        """
        return qubes.tests.VMPREFIX + name

    def init_default_template(
        self, template: TemplateVM | str | None = None
    ) -> None:
        """Set the default template of the test qubesd, by default to the one of
        the system.
        """
        if template is None:
            template = self.host_app.default_template
        elif isinstance(template, str):
            template = self.host_app.domains[template]
        self.app.default_template = str(template)

    async def start(self) -> None:
        """Start qubesd on a copy of qubes.xml, after removing the test qubes
        left behind.
        """
        # keep logs of removed test qubes, they help debugging failed tests
        patch: _Patch = unittest.mock.patch(
            "qubes.vm.qubesvm.QubesVM.remove_logs"
        )
        patch.start()
        self._patches.append(patch)
        # like QubesTestCase: validate only kernels named "unittest*"
        validate_kernel = qubes.app.validate_kernel

        def validate_kernel_patched(
            obj: PropertyHolder, key: str, value: str
        ) -> None:
            if value.startswith("unittest"):
                validate_kernel(obj, key, value)

        patch = unittest.mock.patch(
            "qubes.app.validate_kernel", validate_kernel_patched
        )
        patch.start()
        self._patches.append(patch)

        await self.remove_test_vms()
        qubes.tests.setup_syslog()
        self.log.critical("starting")

        # the real qubes.xml, only to initialize self._app (installed
        # templates etc.)
        self._host_app = qubes.Qubes(
            os.path.join(
                qubes.config.qubes_base_dir,
                qubes.config.system_path["qubes_store_filename"],
            )
        )
        shutil.copy(self._host_app.store, qubes.tests.XMLPATH)
        self._app = qubes.Qubes(qubes.tests.XMLPATH)
        os.environ["QUBES_XML_PATH"] = qubes.tests.XMLPATH
        self._app.register_event_handlers()
        self.servers = await qubes.api.create_servers(
            qubes.api.admin.QubesAdminAPI,
            qubes.api.internal.QubesInternalAPI,
            qubes.api.misc.QubesMiscAPI,
            app=self._app,
            debug=True,
        )
        self._app.add_handler("domain-delete", self._close_qdb_on_remove)

    @staticmethod
    def _close_qdb_on_remove(
        app: Qubes,
        event: str,
        vm: QubesVM,
        **kwargs: object,
    ) -> None:
        """Close the QubesDB connection of a removed qube, and nothing else of
        it.
        """
        # pylint: disable=unused-argument,protected-access
        # only close QubesDB connection, do not perform other (destructive)
        # actions of vm.close()
        if getattr(vm, "_qdb_connection_watch", None) is not None:
            asyncio.get_running_loop().remove_reader(
                vm._qdb_connection_watch.watch_fd()
            )
            vm._qdb_connection_watch.close()
            vm._qdb_connection_watch = None

    async def remove_test_vms(self) -> None:
        """Remove the test qubes with their disks, and the test copy of
        qubes.xml.
        """
        prefixes = [qubes.tests.VMPREFIX]
        if os.path.exists(qubes.tests.XMLPATH):
            app = host_app = None
            try:
                app = self._app or qubes.Qubes(qubes.tests.XMLPATH)
                host_app = self._host_app or qubes.Qubes()
                await qubes.tests.remove_vms_async(
                    qubes.tests.find_test_vms(app, host_app, prefixes),
                    app=self._app,
                )
            except qubes.exc.QubesException:
                pass
            finally:
                if app is not None and app is not self._app:
                    app.close()
                if host_app is not None and host_app is not self._host_app:
                    host_app.close()
                del app, host_app
            os.unlink(qubes.tests.XMLPATH)
        qubes.tests.remove_test_vm_leftovers(prefixes)

    async def stop(self) -> None:
        """Remove the test qubes, stop the API servers and close the apps."""
        try:
            await self.remove_test_vms()
        finally:
            if self.servers:
                for server in self.servers:
                    for sock in server.sockets:
                        os.unlink(sock.getsockname())
                    server.close()
                    # interrupt running admin.Events calls, which keep
                    # references to Qubes() and the libvirt connection
                    server.close_clients()
                await asyncio.gather(
                    *(server.wait_closed() for server in self.servers)
                )
            self.servers = None
            for app in (self._app, self._host_app):
                if app is not None:
                    app.close()
            self._app = self._host_app = None
            # like SystemTestCase.cleanup_gc(): also when the leak checks do
            # not run (a failed test), the next qubesd must not use the
            # closed app
            qubes.api.internal.SystemInfoCache.cache_for_app = None
            for patch in reversed(self._patches):
                patch.stop()
            self._patches.clear()


def legacy_test_name(item: pytest.Function) -> str:
    """Return the name the unittest tests give themselves in logs and JUnit
    XML: module.Class_<template>.test"""
    parts = [item.module.__name__]
    if item.cls is not None:
        cls_name = item.cls.__name__
        params = getattr(getattr(item, "callspec", None), "params", {})
        if isinstance(params.get("template"), str):
            cls_name += "_" + params["template"]
        parts.append(cls_name)
    parts.append(item.originalname)
    return ".".join(parts)


class CreateLocalFile(Protocol):
    """The function the create_local_file fixture gives"""

    def __call__(
        self, filename: str, content: str | bytes, mode: str = "w"
    ) -> None:
        """Write content to the dom0 file filename"""


@pytest.fixture
def create_local_file() -> Iterator[CreateLocalFile]:
    """create_local_file(filename, content, mode="w") writes a dom0 file, which
    is removed after the test"""
    filenames = []

    def create(filename: str, content: str | bytes, mode: str = "w") -> None:
        encoding = None if "b" in mode else "utf-8"
        with open(filename, mode, encoding=encoding) as file:
            file.write(content)
        filenames.append(filename)

    yield create
    for filename in filenames:
        try:
            os.unlink(filename)
        except FileNotFoundError:
            pass


# a process in the service_procs list
ServiceProc = Union[asyncio.subprocess.Process, "AsyncProcess"]


@pytest_asyncio.fixture(loop_scope="session")
async def service_procs() -> AsyncIterator[list[ServiceProc]]:
    """A list for the processes the test leaves running (asyncio ones or
    :py:class:`qubesadmin.tests.integ.AsyncProcess`). They are terminated
    after the test, and killed if they do not end."""
    procs: list[ServiceProc] = []
    yield procs
    for proc in procs:
        with contextlib.suppress(ProcessLookupError):
            proc.terminate()
        try:
            await asyncio.wait_for(proc.communicate(), timeout=10)
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            # a child may still hold its pipes
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(proc.communicate(), timeout=10)


@pytest_asyncio.fixture(loop_scope="session")
async def private_qubesd(
    request: pytest.FixtureRequest,
) -> AsyncIterator[PrivateQubesd]:
    """A PrivateQubesd for the test. It needs qubesd stopped."""
    if not qubes.tests.in_dom0:
        pytest.skip("outside dom0")
    qubesd = PrivateQubesd(legacy_test_name(request.node))
    try:
        await qubesd.start()
        yield qubesd
    finally:
        await qubesd.stop()


# leak checks


class _LeakState(TypedDict):
    """What a test had before it ran, for the leak checks"""

    fds: dict[int, str]
    selector: set[int]
    tasks: set[asyncio.Task[object]]
    handles: int
    objects: set[int]
    loop_problems: NotRequired[list[str]]


_LEAK_STATE = pytest.StashKey[_LeakState]()


def _leak_types() -> tuple[type, ...]:
    """Return the types of objects a test must not leave behind."""
    # pylint: disable=import-outside-toplevel
    import libvirt

    return (
        qubes.Qubes,
        qubes.vm.LocalVM,
        libvirt.virConnect,
        libvirt.virDomain,
    )


def _fds() -> dict[int, str]:
    """Return the open file descriptors above 2, with their targets.

    pytest's output capture replaces 0 to 2 between test phases.
    """
    result = {}
    for name in os.listdir("/proc/self/fd"):
        fd = int(name)
        # pytest's output capture dup2()s over 0-2 between test phases
        if fd <= 2:
            continue
        try:
            result[fd] = os.readlink("/proc/self/fd/" + name)
        except OSError:
            pass  # the fd of listdir() itself, already closed
    return result


def _selector_fds(loop: asyncio.AbstractEventLoop) -> dict[int, object]:
    """Return the file descriptors loop watches, with their data."""
    # pylint: disable=protected-access
    selector = loop._selector  # type: ignore[attr-defined]
    return {key.fd: key.data for key in selector.get_map().values()}


def _scheduled_handles(
    loop: asyncio.AbstractEventLoop,
) -> list[asyncio.TimerHandle]:
    """Return the callbacks scheduled for later on loop that are not
    cancelled.
    """
    # call_later() callbacks; call_soon() ones run while the checks settle
    # pylint: disable=protected-access
    scheduled = loop._scheduled  # type: ignore[attr-defined]
    return [handle for handle in scheduled if not handle.cancelled()]


def _objects(types: tuple[type, ...]) -> dict[int, object]:
    """Return the live objects of the given types, by id."""
    return {
        id(obj): obj
        for obj in gc.get_objects() + gc.garbage
        if isinstance(obj, types)
    }


def _leak_check_enabled(item: pytest.Item) -> bool:
    """Return whether the leak checks run for item."""
    # QubesTestCase does its own checks
    return not _is_unittest(item)


@pytest.fixture(autouse=True)
def _leak_baseline(
    request: pytest.FixtureRequest, _qubes_event_loop: None
) -> Iterator[None]:
    # pylint: disable=redefined-outer-name,unused-argument
    """Snapshot before the test's function-scoped fixtures, so objects of
    higher-scoped fixtures are not blamed on the test"""
    global _current_state
    item = request.node
    if not _leak_check_enabled(item):
        yield
        return
    assert _loop is not None
    gc.collect()
    _current_state = item.stash[_LEAK_STATE] = _LeakState(
        fds=_fds(),
        selector=set(_selector_fds(_loop)),
        tasks=set(asyncio.all_tasks(_loop)),
        handles=len(_scheduled_handles(_loop)),
        objects=set(_objects(_leak_types())),
    )
    yield
    # still in the teardown phase: "never awaited" warnings and unclosed
    # resources freed here are reported for this test
    gc.collect()


def _drop_failure_refs(item: pytest.Item) -> None:
    """Drop the references pytest keeps to a failed test's exception and fixture
    values, so they do not count as leaks.
    """
    # pytest keeps the failed test's exception in sys.last_* (for pdb), and
    # its frames keep every local of the test alive
    for name in ("last_exc", "last_value"):
        exc = getattr(sys, name, None)
        while exc is not None:
            traceback.clear_frames(exc.__traceback__)
            exc = exc.__context__
    if getattr(sys, "last_traceback", None) is not None:
        traceback.clear_frames(sys.last_traceback)
    # the exception itself may hold objects too (AttributeError.obj); the
    # report and --pdb are done by now
    for name in ("last_exc", "last_value", "last_type", "last_traceback"):
        if hasattr(sys, name):
            delattr(sys, name)
    # fixture values stay in item.funcargs until the end of the test protocol
    funcargs = getattr(item, "funcargs", None)
    if isinstance(funcargs, dict):
        funcargs.clear()


async def _settle(problems: list[str]) -> None:
    """Let pending libvirt events and loop callbacks run, and add to problems if
    the events do not drain.
    """
    gc.collect()
    impl = qubes.tests.libvirt_event_impl
    if impl is not None:
        try:
            await asyncio.wait_for(impl.drain(), timeout=LIBVIRT_DRAIN_TIMEOUT)
        except asyncio.TimeoutError:
            problems.append(
                "libvirt events not drained after {}s, pending: {!r}".format(
                    # pylint: disable=protected-access
                    LIBVIRT_DRAIN_TIMEOUT,
                    impl._pending,
                )
            )
    for _ in range(2):
        await asyncio.sleep(0)


async def _check_tasks(state: _LeakState, problems: list[str]) -> None:
    """Cancel the tasks a test left running, and add their stacks to
    problems.
    """
    new = [
        t
        for t in asyncio.all_tasks() - state["tasks"] - {asyncio.current_task()}
        if not t.done()
    ]
    if not new:
        return
    lines = []
    for task in new:
        buf = io.StringIO()
        task.print_stack(limit=3, file=buf)
        lines.append("  " + buf.getvalue().strip().replace("\n", "\n  "))
        task.cancel()
    await asyncio.wait(new, timeout=CANCEL_TIMEOUT)
    problems.append(
        "{} task(s) left running (cancelled now):\n{}".format(
            len(new), "\n".join(lines)
        )
    )


async def _loop_checks_async(state: _LeakState) -> list[str]:
    """Run the event loop checks of a test and return the problems found."""
    problems: list[str] = []
    await _settle(problems)
    await _check_tasks(state, problems)
    await _settle(problems)
    _check_loop(asyncio.get_running_loop(), state, problems)
    return problems


def _check_loop(
    loop: asyncio.AbstractEventLoop, state: _LeakState, problems: list[str]
) -> None:
    """Add to problems the callbacks and watched fds the test left on loop."""
    handles = _scheduled_handles(loop)
    if len(handles) > state["handles"]:
        problems.append(
            "callbacks still scheduled on the loop:\n"
            + "\n".join("  {!r}".format(h) for h in handles)
        )
    new = {
        fd: data
        for fd, data in _selector_fds(loop).items()
        if fd not in state["selector"]
    }
    if new:
        problems.append(
            "fds still watched by the loop:\n"
            + "\n".join("  fd {}: {!r}".format(fd, d) for fd, d in new.items())
        )


def _safe_repr(obj: object) -> str:
    """Return repr() of obj, also for a half-removed qube without a name"""
    try:
        return repr(obj)
    except Exception:  # pylint: disable=broad-exception-caught
        return "<{} at {:#x}>".format(type(obj).__name__, id(obj))


def _check_objects(
    item: pytest.Item, state: _LeakState, problems: list[str]
) -> None:
    """Add to problems the Qubes and libvirt objects that outlived the test,
    with what refers to them.
    """
    # last, as code running on the loop may fill this cache again
    qubes.api.internal.SystemInfoCache.cache_for_app = None
    gc.collect()
    leaked = [
        obj
        for oid, obj in _objects(_leak_types()).items()
        if oid not in state["objects"]
    ]
    if not leaked:
        return
    lines = [
        "  {} referenced by: {}".format(
            _safe_repr(obj),
            ", ".join(
                [
                    type(ref).__name__
                    for ref in gc.get_referrers(obj)
                    if ref is not leaked
                ][:5]
            ),
        )
        for obj in leaked[:10]
    ]
    try:
        import objgraph  # pylint: disable=import-outside-toplevel
    except ImportError:
        pass
    else:
        # openQA uploads these
        filename = "/tmp/objgraph-{}.png".format(
            item.nodeid.replace("/", "_").replace("::", ".")
        )
        objgraph.show_backrefs(
            leaked[:10],
            max_depth=15,
            extra_info=qubes.tests.extra_info,
            filename=filename,
        )
        lines.append("  backrefs graph: " + filename)
    del leaked
    problems.append("objects outlived the test:\n" + "\n".join(lines))


def _check_fds(state: _LeakState, problems: list[str]) -> None:
    """Add to problems the file descriptors the test left open."""
    new = {
        fd: target
        for fd, target in _fds().items()
        if state["fds"].get(fd) != target
    }
    if new:
        problems.append(
            "fds left open:\n"
            + "\n".join(
                "  {} -> {}".format(fd, t) for fd, t in sorted(new.items())
            )
        )


class LeakError(AssertionError):
    """A test left resources behind"""


# tryfirst: the outermost wrapper, so this runs after the logging plugin
# dropped the test's log records
@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_teardown(
    item: pytest.Item, nextitem: pytest.Item | None
) -> Generator[None, None, None]:
    """Fail a test in its teardown if it left tasks, loop callbacks, fds or
    Qubes and libvirt objects behind.
    """
    # pylint: disable=unused-argument
    global _current_state
    teardown_error = None
    try:
        result = yield
    except Exception as e:  # pylint: disable=broad-except
        # still check, and cancel leftover tasks, before reporting it
        teardown_error = e
    state = item.stash.get(_LEAK_STATE, None)
    if state is None:
        if teardown_error is not None:
            raise teardown_error
        return result
    del item.stash[_LEAK_STATE]
    _current_state = None
    _drop_failure_refs(item)
    if "loop_problems" in state:
        # the last test: the loop checks ran before the loop was closed
        problems = state["loop_problems"]
        gc.collect()
    else:
        assert _loop is not None
        problems = _loop.run_until_complete(_loop_checks_async(state))
    _check_objects(item, state, problems)
    _check_fds(state, problems)
    if teardown_error is not None:
        if problems:
            teardown_error.add_note("\n".join(problems))
        raise teardown_error
    if problems:
        raise LeakError("\n".join(problems))
    return result
