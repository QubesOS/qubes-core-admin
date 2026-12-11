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

"""Tests of qubes/tests/plugin.py and qubes/tests/conftest.py: most run
pytest on sample tests in a temporary package that uses the Qubes conftest"""

import os
import signal
import socket
import subprocess
import sys
import textwrap
import time
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from pathlib import Path
from typing import TypedDict

import pytest

import qubes
import qubes.config
import qubes.tests.conftest
import qubes.tests.plugin

CONFTEST = """\
from qubes.tests.conftest import *
"""

# exit code, output, {(classname, name): outcome}
_RunResult = tuple[int, str, dict[tuple[str | None, str | None], str]]


def run_samples(
    tmp_path: Path,
    source: str,
    *args: str,
    env: dict[str, str] | None = None,
    unset: Iterable[str] = (),
    conftest: str = "",
    conftest_end: str = "",
) -> _RunResult:
    """Run pytest on source as the module samplepkg.samples. Return the exit
    code, the output, and {(classname, name): outcome} from the JUnit XML."""
    pkg = tmp_path / "samplepkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "conftest.py").write_text(conftest + CONFTEST + conftest_end)
    (pkg / "samples.py").write_text(textwrap.dedent(source))
    return run_pytest(
        tmp_path, str(pkg / "samples.py"), *args, env=env, unset=unset
    )


def run_pytest(
    tmp_path: Path,
    *args: str,
    env: dict[str, str] | None = None,
    unset: Iterable[str] = (),
) -> _RunResult:
    """Run pytest with args and tmp_path on sys.path. Return the exit code, the
    output, and {(classname, name): outcome} from the JUnit XML."""
    xml = tmp_path / "junit.xml"
    run_env = dict(os.environ, **(env or {}))
    # pytest does not shorten the lines of its short test summary when CI or
    # BUILD_NUMBER is set: give the same output in CI as outside
    for name in (*unset, "CI", "BUILD_NUMBER"):
        run_env.pop(name, None)
    # the directory holding the qubes package: the current directory is
    # not on sys.path in the subprocess
    qubes_root = os.path.dirname(os.path.dirname(qubes.__file__))
    run_env["PYTHONPATH"] = os.pathsep.join(
        [str(tmp_path), qubes_root]
        + sys.path[1:]
        + [run_env.get("PYTHONPATH", "")]
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "-o",
            "junit_family=xunit1",
            "--junitxml",
            str(xml),
            *args,
        ],
        cwd=tmp_path,
        env=run_env,
        capture_output=True,
        text=True,
        check=False,
        # no controlling terminal, for QUBES_TEST_WAIT_ON_FAIL
        start_new_session=True,
    )
    results: dict[tuple[str | None, str | None], str] = {}
    if xml.exists():
        for case in ET.parse(xml).iter("testcase"):
            outcome = "passed"
            for tag in ("skipped", "failure", "error"):
                if case.find(tag) is not None:
                    outcome = tag
            # the names conftest.py records, as openQA's convert_junit.py
            # reads them
            names = {
                prop.get("name"): prop.get("value")
                for prop in case.iter("property")
            }
            key = (
                names.get("classname", case.get("classname")),
                names.get("name", case.get("name")),
            )
            # a failed test with a failing teardown has two testcases
            if results.get(key, "passed") == "passed":
                results[key] = outcome
    return proc.returncode, proc.stdout + proc.stderr, results


def test_010_leak_checks(tmp_path: Path) -> None:
    """leaked tasks, callbacks, fds, never awaited coroutines and unclosed
    files fail the test that left them, the last test of the run too"""
    rc, out, results = run_samples(
        tmp_path,
        """\
        import asyncio
        import os

        import pytest

        KEEP = []

        async def coro():
            pass

        class TC_00_Leaks:
            __test__ = True

            async def test_000_task(self):
                asyncio.get_running_loop().create_task(asyncio.sleep(100))

            async def test_001_callback(self):
                asyncio.get_running_loop().call_later(100, print)

            def test_002_fd(self):
                KEEP.append(os.open("/dev/null", os.O_RDONLY))

            def test_003_never_awaited(self):
                coro()

            def test_004_unclosed_file(self):
                open("/dev/null")


            async def test_006_clean(self):
                await asyncio.sleep(0)

            async def test_999_task_in_last_test(self):
                asyncio.get_running_loop().create_task(asyncio.sleep(100))
        """,
    )
    assert rc == 1, out
    cls = "samplepkg.samples.TC_00_Leaks"
    assert results == {
        (cls, "test_000_task"): "error",
        (cls, "test_001_callback"): "error",
        (cls, "test_002_fd"): "error",
        (cls, "test_003_never_awaited"): "failure",
        (cls, "test_004_unclosed_file"): "failure",
        (cls, "test_006_clean"): "passed",
        (cls, "test_999_task_in_last_test"): "error",
    }, out
    assert out.count("task(s) left running") == 2, out


def test_020_timeouts(tmp_path: Path) -> None:
    """async tests and async fixtures time out"""
    rc, out, results = run_samples(
        tmp_path,
        """\
        import asyncio

        import pytest
        import pytest_asyncio

        @pytest_asyncio.fixture(loop_scope="session")
        async def slow_setup():
            await asyncio.sleep(100)
            yield

        @pytest_asyncio.fixture(loop_scope="session")
        async def slow_teardown():
            yield
            await asyncio.sleep(100)

        class TC_00_Timeouts:
            __test__ = True

            @pytest.mark.async_timeout(500)
            async def test_000_marker(self):
                await asyncio.sleep(100)

            async def test_001_default(self):
                await asyncio.sleep(100)

            async def test_002_fixture_setup(self, slow_setup):
                pass

            async def test_003_fixture_teardown(self, slow_teardown):
                pass

            async def test_004_fast(self):
                await asyncio.sleep(0)
        """,
        # 0.9 s by default, 0.5 s for the mark
        env={"QUBES_TEST_TIMEOUT_FACTOR": "0.001"},
    )
    assert rc == 1, out
    cls = "samplepkg.samples.TC_00_Timeouts"
    assert results == {
        (cls, "test_000_marker"): "failure",
        (cls, "test_001_default"): "failure",
        (cls, "test_002_fixture_setup"): "error",
        (cls, "test_003_fixture_teardown"): "error",
        (cls, "test_004_fast"): "passed",
    }, out
    assert "test timed out after 0.5s" in out
    assert "setup of fixture slow_setup timed out after 0.9s" in out
    assert "teardown of fixture slow_teardown timed out after 0.9s" in out


def test_030_templates(tmp_path: Path) -> None:
    """per-template runs, with the JUnit names of per-template classes"""
    rc, out, results = run_samples(
        tmp_path,
        """\
        import pytest

        class TC_00_Tpl:
            __test__ = True

            def test_000(self, template):
                assert template in ("fedora-42", "debian-13")

            @pytest.mark.include_dom0
            def test_001(self, template):
                pass
        """,
        env={"QUBES_TEST_TEMPLATES": "fedora-42 debian-13"},
    )
    assert rc == 0, out
    assert set(results) == {
        ("samplepkg.samples.TC_00_Tpl_fedora-42", "test_000"),
        ("samplepkg.samples.TC_00_Tpl_debian-13", "test_000"),
        ("samplepkg.samples.TC_00_Tpl", "test_001"),
        ("samplepkg.samples.TC_00_Tpl_fedora-42", "test_001"),
        ("samplepkg.samples.TC_00_Tpl_debian-13", "test_001"),
    }, out


def test_031_templates_none(tmp_path: Path) -> None:
    """with no templates (outside dom0), per-template tests are skipped"""
    if qubes.tests.in_dom0:
        pytest.skip("dom0 has templates")
    rc, out, results = run_samples(
        tmp_path,
        """\
        class TC_00_Tpl:
            __test__ = True

            def test_000(self, template):
                pass
        """,
        unset=("QUBES_TEST_TEMPLATES",),
    )
    assert rc == 0, out
    assert list(results.values()) == ["skipped"], out


def test_040_loop_scope(tmp_path: Path) -> None:
    """async fixtures on another event loop are refused"""
    rc, out, results = run_samples(
        tmp_path,
        """\
        import pytest_asyncio

        @pytest_asyncio.fixture
        async def other_loop():
            yield

        class TC_00_Scope:
            __test__ = True

            async def test_000(self, other_loop):
                pass
        """,
    )
    assert rc == 1, out
    assert list(results.values()) == ["error"], out
    assert "Qubes tests run on the session event loop" in out


def test_041_unittest_shares_loop(tmp_path: Path) -> None:
    """unittest-based tests run with the session loop as current loop"""
    rc, out, _ = run_samples(
        tmp_path,
        """\
        import asyncio
        import unittest

        LOOPS = []

        class TC_00_Native:
            __test__ = True

            async def test_000(self):
                LOOPS.append(asyncio.get_running_loop())

        class TC_10_Unittest(unittest.TestCase):
            def test_000(self):
                assert asyncio.get_event_loop() is LOOPS[0]
        """,
    )
    assert rc == 0, out


def test_042_failed_test_exception_not_leaked(tmp_path: Path) -> None:
    """objects held by the exception of a failed test, like AttributeError.obj
    or the exception args, do not count as leaked"""
    rc, out, results = run_samples(
        tmp_path,
        """\
        import qubes

        class TC_00_Failing:
            __test__ = True

            async def test_000_attribute(self, tmp_path):
                app = qubes.Qubes(
                    str(tmp_path / "q.xml"), load=False, offline_mode=True
                )
                app.no_such_attr

            async def test_001_args(self, tmp_path):
                app = qubes.Qubes(
                    str(tmp_path / "q.xml"), load=False, offline_mode=True
                )
                raise RuntimeError(app)
        """,
    )
    assert rc == 1, out
    assert list(results.values()) == ["failure", "failure"], out
    assert "outlived the test" not in out, out


def fake_dist(tmp_path: Path, entry_points: str) -> None:
    """Make a fake installed distribution with the given entry_points.txt
    content, found with tmp_path on sys.path"""
    dist = tmp_path / "fake_extra-1.0.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: fake-extra\nVersion: 1.0\n"
    )
    (dist / "entry_points.txt").write_text(entry_points)


def test_043_extra_unittest_tests(tmp_path: Path) -> None:
    """qubes.tests.extra collects the unittest extra tests, also with
    pytest-asyncio, which gives a list of nodes for a class"""
    fake_dist(
        tmp_path,
        "[qubes.tests.extra]\nfakeextra = fakeextra.tests:list_tests\n",
    )
    pkg = tmp_path / "fakeextra"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "tests.py").write_text(textwrap.dedent("""\
            import unittest

            class TC_00_Unit(unittest.TestCase):
                def test_000(self):
                    pass

            def list_tests():
                return [TC_00_Unit]
            """))
    rc, out, results = run_pytest(
        tmp_path,
        "--pyargs",
        "qubes.tests.extra",
        env={"QUBES_TEST_EXTRA_INCLUDE": "fakeextra"},
    )
    assert rc == 0, out
    assert results == {
        ("fakeextra.tests.TC_00_Unit", "test_000"): "passed",
    }, out


def test_050_wait_on_fail_without_terminal(tmp_path: Path) -> None:
    """QUBES_TEST_WAIT_ON_FAIL without a terminal does not break the run"""
    rc, out, results = run_samples(
        tmp_path,
        """\
        class TC_00_Fail:
            __test__ = True

            def test_000(self):
                assert False

            def test_001(self):
                pass
        """,
        env={"QUBES_TEST_WAIT_ON_FAIL": "1"},
    )
    assert rc == 1, out
    assert "INTERNALERROR" not in out
    assert sorted(results.values()) == ["failure", "passed"], out


def test_051_sigterm(tmp_path: Path) -> None:
    """SIGTERM stops the run after the current test and its cleanup"""
    pkg = tmp_path / "samplepkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "conftest.py").write_text(CONFTEST)
    mark = tmp_path / "cleaned"
    started = tmp_path / "started"
    (pkg / "samples.py").write_text(textwrap.dedent("""\
            import time
            import unittest

            class TC_00_Slow(unittest.TestCase):
                def setUp(self):
                    self.addCleanup(
                        lambda: open({mark!r}, "a").write(self.id() + "\\n")
                    )

                def test_000(self):
                    open({started!r}, "w").close()
                    time.sleep(3)

                def test_001(self):
                    time.sleep(3)
            """.format(mark=str(mark), started=str(started))))
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(tmp_path), os.path.dirname(os.path.dirname(qubes.__file__))]
        + sys.path[1:]
    )
    with subprocess.Popen(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            str(pkg / "samples.py"),
        ],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    ) as proc:
        for _ in range(300):
            if started.exists():
                break
            time.sleep(0.1)
        proc.send_signal(signal.SIGTERM)
        out, _ = proc.communicate(timeout=60)
    assert proc.returncode == 2, out
    assert mark.read_text().splitlines() == [
        "samplepkg.samples.TC_00_Slow.test_000"
    ], out


MIXED_SAMPLES = """\
import pytest

@pytest.fixture
def admin_app():
    pass

class TC_00_Private:
    __test__ = True

    def test_000(self, private_qubesd):
        pass

class TC_10_System:
    __test__ = True

    def test_000(self, admin_app):
        pass
"""


# only for tests stopping at collection: nothing else works like dom0
# (with the system qubesd: no cleanup of real test qube leftovers)
FORCE_DOM0 = """\
import qubes.tests
qubes.tests.in_dom0 = True
import qubes.tests.conftest
qubes.tests.conftest._remove_leftovers = lambda: None
"""

# for samples defining admin_app themselves (the CI has no qubesadmin)
NO_ADMIN_PLUGIN_NEEDED = """
import pytest
import qubes.tests.conftest

_configure = pytest_configure

@pytest.hookimpl(trylast=True)
def pytest_configure(config):
    _configure(config)
    qubes.tests.conftest._admin_plugin = True
"""


def test_060_system_qubesd_tests_first(tmp_path: Path) -> None:
    """tests using the system qubesd run before those running their own"""
    rc, out, _ = run_samples(
        tmp_path,
        MIXED_SAMPLES,
        "--collect-only",
        "-q",
        conftest=FORCE_DOM0,
        conftest_end=NO_ADMIN_PLUGIN_NEEDED,
    )
    assert rc == 0, out
    lines = [line for line in out.splitlines() if "::" in line]
    assert ["TC_10" in line for line in lines] == [True, False], out


def test_061_qubesd_modes_mixed_outside_dom0(tmp_path: Path) -> None:
    """outside dom0 both kinds are skipped"""
    if qubes.tests.in_dom0:
        pytest.skip("in dom0")
    rc, out, results = run_samples(tmp_path, MIXED_SAMPLES)
    assert rc == 0, out
    assert sorted(results.values()) == ["skipped", "skipped"], out


class _SystemctlState(TypedDict):
    running: bool
    answers: bool
    calls: list[str]


@pytest.fixture
def systemctl(monkeypatch: pytest.MonkeyPatch) -> _SystemctlState:
    """Fake the qubesd service state and sudo systemctl. Return the calls."""
    state: _SystemctlState = {"running": True, "answers": False, "calls": []}
    conftest = qubes.tests.conftest

    def fake_systemctl(action: str) -> None:
        state["calls"].append(action)
        state["running"] = action == "start"

    monkeypatch.setattr(conftest, "_systemctl", fake_systemctl)
    monkeypatch.setattr(conftest, "_qubesd_running", lambda: state["running"])

    def fake_free_qubesd_sockets() -> None:
        if state["answers"]:
            raise conftest._OtherQubesd()

    monkeypatch.setattr(
        conftest, "_free_qubesd_sockets", fake_free_qubesd_sockets
    )
    monkeypatch.setattr(
        conftest, "_remove_private_qubesd_sockets", lambda: None
    )
    return state


def test_062_qubesd_state(
    systemctl: _SystemctlState,
) -> None:  # pylint: disable=redefined-outer-name
    """qubesd is stopped for tests running their own, started for tests
    using it, and put back as it was at the end"""
    # pylint: disable=protected-access
    conftest = qubes.tests.conftest
    state: dict[str, bool] = {}
    conftest._set_qubesd_state("system", state)
    conftest._set_qubesd_state(None, state)
    assert systemctl["calls"] == []
    conftest._set_qubesd_state("private", state)
    conftest._set_qubesd_state("private", state)
    assert systemctl["calls"] == ["stop"]
    conftest._set_qubesd_state("system", state)
    assert systemctl["calls"] == ["stop", "start"]
    conftest._set_qubesd_state("private", state)
    conftest._restore_qubesd_state(was_running=True)
    assert systemctl["calls"] == ["stop", "start", "stop", "start"]
    conftest._restore_qubesd_state(was_running=False)
    assert systemctl["calls"][-1] == "stop"


def test_063_other_qubesd(systemctl: _SystemctlState) -> None:
    """a qubesd not started by systemd makes private tests refuse to run"""
    # pylint: disable=redefined-outer-name,protected-access
    systemctl["running"] = False
    systemctl["answers"] = True
    with pytest.raises(qubes.tests.conftest._OtherQubesd):
        qubes.tests.conftest._set_qubesd_state("private", {})


def test_064_system_tests_outside_dom0(tmp_path: Path) -> None:
    """tests using the system qubesd are skipped outside dom0"""
    if qubes.tests.in_dom0:
        pytest.skip("in dom0")
    rc, out, results = run_samples(
        tmp_path,
        """\
        import pytest

        @pytest.fixture
        def admin_app():
            pass

        class TC_10_System:
            __test__ = True

            def test_000(self, admin_app):
                pass

            def test_001(self):
                pass
        """,
    )
    assert rc == 0, out
    assert sorted(results.values()) == ["passed", "skipped"], out


def test_065_admin_fixtures_available(tmp_path: Path) -> None:
    """the fixtures of qubesadmin.tests.integ named in the docs are there"""
    pytest.importorskip("qubesadmin.tests.integ")
    rc, out, results = run_samples(
        tmp_path,
        """\
        def test_000(allow_global_changes, request):
            for name in ("admin_app", "make_vm"):
                assert request._fixturemanager.getfixturedefs(
                    name, request.node
                ), name
        """,
    )
    assert rc == 0, out
    assert list(results.values()) == ["passed"], out


# so the session event loop fixture does not register libvirt events
FAKE_LIBVIRT_EVENTS = """\
class _FakeLibvirtEvents:
    _pending = ()

    async def drain(self):
        pass

qubes.tests.libvirt_event_impl = _FakeLibvirtEvents()
"""

# never touch the real qubesd (this may run in dom0)
FAKE_QUBESD_SOCKETS = """\
import qubes.tests.conftest
qubes.tests.conftest._free_qubesd_sockets = lambda: None
qubes.tests.conftest._remove_private_qubesd_sockets = lambda: None
"""

FAKE_SYSTEMCTL = """\
#!/bin/sh
# usage like systemctl; state in $FAKE_STATE, calls logged to $FAKE_LOG
echo "$@" >> "$FAKE_LOG"
case "$1" in
    is-active) cat "$FAKE_STATE";;
    start) echo active > "$FAKE_STATE";;
    stop) echo inactive > "$FAKE_STATE";;
esac
"""

PRIVATE_SAMPLES = """\
import pytest

@pytest.fixture
def private_qubesd():
    pass

class TC_00_Private:
    __test__ = True

    def test_000(self, private_qubesd):
        pass

    @pytest.mark.skipif(True, reason="skipped")
    def test_001(self, private_qubesd):
        pass

    def test_002(self, private_qubesd):
        pytest.exit("stopped")

    def test_003(self, private_qubesd, interrupted_teardown):
        raise KeyboardInterrupt

@pytest.fixture(scope="session")
def interrupted_teardown():
    yield
    raise KeyboardInterrupt
"""


@pytest.mark.parametrize(
    "select, expected, expected_rc",
    [
        ("test_000", ["stop", "start"], 0),
        ("test_001", [], 0),
        ("test_002", ["stop", "start"], 2),
        # pytest itself ends with a traceback then
        ("test_003", ["stop", "start"], None),
    ],
)
def test_066_qubesd_state_wiring(
    tmp_path: Path, select: str, expected: list[str], expected_rc: int | None
) -> None:
    """qubesd is stopped for a test running its own and started again at the
    end, also after pytest.exit() or an interrupt in the cleanup, and a skipped
    test does not change it"""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "systemctl").write_text(FAKE_SYSTEMCTL)
    (bindir / "sudo").write_text(
        '#!/bin/sh\n[ "$1" = -n ] && shift\nexec "$@"\n'
    )
    for script in bindir.iterdir():
        script.chmod(0o755)
    state = tmp_path / "state"
    state.write_text("active\n")
    log = tmp_path / "log"
    log.write_text("")
    rc, out, _ = run_samples(
        tmp_path,
        PRIVATE_SAMPLES,
        "-k",
        select,
        conftest=FORCE_DOM0 + FAKE_LIBVIRT_EVENTS + FAKE_QUBESD_SOCKETS,
        env={
            "PATH": str(bindir) + os.pathsep + os.environ["PATH"],
            "FAKE_STATE": str(state),
            "FAKE_LOG": str(log),
        },
    )
    if expected_rc is None:
        assert rc != 0, out
    else:
        assert rc == expected_rc, out
    actions = [
        line.split()[0]
        for line in log.read_text().splitlines()
        if not line.startswith("is-active")
    ]
    assert actions == expected, out
    assert state.read_text().strip() == "active"


def test_067_no_admin_plugin_in_dom0(tmp_path: Path) -> None:
    """in dom0, a test using the system qubesd without the qubesadmin
    plugin stops the run instead of being skipped"""
    rc, out, _ = run_samples(
        tmp_path,
        """\
        import pytest

        @pytest.fixture
        def admin_app():
            pass

        def test_000(admin_app):
            pass
        """,
        conftest=FORCE_DOM0
        + FAKE_QUBESD_SOCKETS
        + "qubes.tests.conftest._module_exists = lambda name: False\n",
    )
    assert rc == pytest.ExitCode.USAGE_ERROR, out
    assert "python3-qubesadmin" in out, out


def test_068_admin_app_with_private_qubesd(tmp_path: Path) -> None:
    """a test cannot use both the system qubesd and its own"""
    rc, out, _ = run_samples(
        tmp_path,
        """\
        import pytest

        @pytest.fixture
        def admin_app():
            pass

        @pytest.fixture
        def private_qubesd():
            pass

        def test_000(admin_app, private_qubesd):
            pass
        """,
    )
    assert rc == pytest.ExitCode.USAGE_ERROR, out
    assert "cannot be used together" in out, out


def test_069_own_leftover_qubesd(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """the sockets of an in-process qubesd of this run do not count as
    another qubesd: they are removed"""
    # pylint: disable=protected-access
    sockname = str(tmp_path / "qubesd.sock")
    removed = []
    monkeypatch.setattr(qubes.api.admin.QubesAdminAPI, "SOCKNAME", sockname)
    monkeypatch.setattr(
        qubes.tests.conftest,
        "_remove_private_qubesd_sockets",
        lambda: removed.append(True),
    )
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(sockname)
        server.listen()
        qubes.tests.conftest._free_qubesd_sockets()
    assert removed


def test_070_make_vm_only_outside_dom0(tmp_path: Path) -> None:
    """outside dom0, a test using only make_vm without the qubesadmin plugin is
    skipped, not an error for the missing fixture"""
    if qubes.tests.in_dom0:
        pytest.skip("in dom0")
    rc, out, results = run_samples(
        tmp_path,
        """\
        def test_000(make_vm):
            pass
        """,
        conftest="import qubes.tests.conftest\n"
        "qubes.tests.conftest._module_exists = lambda name: False\n",
    )
    assert rc == 0, out
    assert list(results.values()) == ["skipped"], out


def test_072_leftovers_keep(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """leftover removal spares the qubes to keep, also their LVM volumes"""
    removed: dict[str, list[str]] = {"libvirt": [], "lvm": []}

    class Dom:
        """A libvirt domain"""

        def __init__(self, name: str) -> None:
            self._name = name

        def name(self) -> str:
            """Its name"""
            return self._name

    class Conn:
        """A libvirt connection"""

        @staticmethod
        def listAllDomains() -> list[Dom]:  # pylint: disable=invalid-name
            """The domains"""
            return [Dom("test-inst-gone"), Dom("test-inst-kept")]

        def close(self) -> None:
            """Close it"""

    monkeypatch.setattr(
        qubes.tests.libvirt, "open", lambda uri: Conn(), raising=False
    )
    monkeypatch.setattr(
        qubes.tests,
        "_remove_vm_libvirt",
        lambda dom: removed["libvirt"].append(dom.name()),
    )
    monkeypatch.setattr(qubes.config, "qubes_base_dir", str(tmp_path))
    appvms = tmp_path / qubes.config.system_path["qubes_appvms_dir"]
    for name in ("test-inst-gone", "test-inst-kept", "work"):
        (appvms / name).mkdir(parents=True)
    monkeypatch.setattr(
        qubes.tests.subprocess,
        "check_output",
        lambda cmd: b"qubes_dom0/vm-test-inst-gone-private\n"
        b"qubes_dom0/vm-test-inst-kept-private\n"
        b"qubes_dom0/vm-work-private\n",
    )
    monkeypatch.setattr(
        qubes.tests.subprocess,
        "check_call",
        lambda cmd, **kwargs: removed["lvm"].extend(cmd[3:]),
    )
    qubes.tests.remove_test_vm_leftovers(
        ["test-inst-"], keep={"test-inst-kept", "work"}
    )
    assert removed["libvirt"] == ["test-inst-gone"]
    assert sorted(p.name for p in appvms.iterdir()) == [
        "test-inst-kept",
        "work",
    ]
    assert removed["lvm"] == ["qubes_dom0/vm-test-inst-gone-private"]


def test_073_system_qube_names(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """the names of the qubes are read from the system qubes.xml"""
    monkeypatch.setattr(qubes.config, "qubes_base_dir", str(tmp_path))
    (tmp_path / qubes.config.system_path["qubes_store_filename"]).write_text(
        """\
<qubes version="3.0">
  <properties><property name="default_netvm">sys-net</property></properties>
  <domains>
    <domain id="domain-0" class="AdminVM">
      <properties><property name="name">dom0</property></properties>
    </domain>
    <domain id="domain-1" class="AppVM">
      <properties>
        <property name="label">red</property>
        <property name="name">test-inst-kept</property>
      </properties>
    </domain>
  </domains>
</qubes>
"""
    )
    assert qubes.tests.system_qube_names() == {"dom0", "test-inst-kept"}


def test_074_has_failed_and_local_file(tmp_path: Path) -> None:
    """has_failed() tells a fixture whether its test failed, and
    create_local_file removes its files after the test"""
    log = tmp_path / "log"
    rc, out, _ = run_samples(
        tmp_path,
        f"""\
        import pytest
        import qubes.tests.plugin

        @pytest.fixture
        def record(request):
            yield
            with open({str(log)!r}, "a") as f:
                f.write("%s\\n" % qubes.tests.plugin.has_failed(request))

        def test_000(record, create_local_file):
            create_local_file({str(tmp_path / "f")!r}, "x")

        def test_001(record):
            assert False
        """,
    )
    assert rc == 1, out
    assert log.read_text().split() == ["False", "True"], out
    assert not (tmp_path / "f").exists()
