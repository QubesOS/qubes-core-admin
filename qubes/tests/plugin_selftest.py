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

"""Tests of qubes/tests/plugin.py: each runs pytest on sample tests in a
temporary package that uses the Qubes conftest"""

import os
import subprocess
import sys
import textwrap
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from pathlib import Path

import pytest

import qubes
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
) -> _RunResult:
    """Run pytest on source as the module samplepkg.samples. Return the exit
    code, the output, and {(classname, name): outcome} from the JUnit XML."""
    pkg = tmp_path / "samplepkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "conftest.py").write_text(CONFTEST)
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
