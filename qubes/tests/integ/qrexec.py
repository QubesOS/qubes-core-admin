#
# The Qubes OS Project, https://www.qubes-os.org/
#
# Copyright (C) 2014-2020
#                   Marek Marczykowski-Górecki <marmarek@invisiblethingslab.com>
# Copyright (C) 2015  Wojtek Porczyk <woju@invisiblethingslab.com>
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

"""Tests using the system qubesd through the Admin API, with the admin_app and
make_vm fixtures of qubesadmin.tests.integ."""

import asyncio
import contextlib
import os
import subprocess
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

import qubes.tests
import qubes.tests.plugin
from qubes.tests.plugin import CreateLocalFile, ServiceProc

if TYPE_CHECKING:
    from qubesadmin.tests.integ import AsyncVM, MakeVM


TEST_DATA = b"0123456789" * 1024

# pylint: disable=redefined-outer-name


@pytest_asyncio.fixture(loop_scope="session")
async def testvm1(make_vm: "MakeVM", template: str) -> "AsyncVM":
    """Return a new AppVM vm1 of the template under test."""
    return await make_vm("vm1", template=template)


@pytest_asyncio.fixture(loop_scope="session")
async def testvm2(make_vm: "MakeVM", template: str) -> "AsyncVM":
    """Return a new AppVM vm2 of the template under test."""
    return await make_vm("vm2", template=template)


@pytest_asyncio.fixture(loop_scope="session", autouse=True)
async def _qrexec_teardown(
    request: pytest.FixtureRequest,
    testvm1: "AsyncVM",
    testvm2: "AsyncVM",
    service_procs: list[ServiceProc],
) -> AsyncIterator[None]:
    """After each test, log the session errors of running test qubes if it
    failed, and remove the test.Socket service.
    """
    # pylint: disable=unused-argument
    # service_procs: its processes are terminated after this
    yield
    try:
        if qubes.tests.plugin.has_failed(request):
            for vm in (testvm1, testvm2):
                if vm.is_running():
                    p = await vm.run(
                        "cat /home/user/.xsession-errors",
                        autostart=False,
                        stdin=subprocess.DEVNULL,
                        stdout=None,
                        stderr=None,
                    )
                    await asyncio.wait_for(p.communicate(), timeout=30)
    finally:
        # socket-based qrexec tests:
        if os.path.exists("/etc/qubes-rpc/test.Socket"):
            os.unlink("/etc/qubes-rpc/test.Socket")


async def _wait_for_socket_setup(vm: "AsyncVM") -> None:
    """Wait up to 10 seconds for the test.Socket service to exist in vm, and
    fail otherwise.
    """
    try:
        await asyncio.wait_for(
            vm.run_for_stdio(
                "while ! test -e /etc/qubes-rpc/test.Socket;"
                " do sleep 0.1; done"
            ),
            timeout=10,
        )
    except asyncio.TimeoutError:
        pytest.fail("waiting for /etc/qubes-rpc/test.Socket in VM timed out")


class TC_00_Qrexec:
    """Tests of qrexec calls between dom0 and qubes of the template under
    test.
    """

    __test__ = True

    async def test_050_qrexec_simple_eof(self, testvm1: "AsyncVM") -> None:
        """Test for data and EOF transmission dom0->VM"""

        # XXX is this still correct? this is no longer simple qrexec,
        # but qubes.VMShell

        await testvm1.start()
        try:
            stdout, stderr = await asyncio.wait_for(
                testvm1.run_for_stdio("cat", input=TEST_DATA),
                timeout=10,
            )
        except asyncio.TimeoutError:
            pytest.fail(
                "Timeout, probably EOF wasn't transferred to the VM process"
            )

        assert stdout == TEST_DATA, "Received data differs from what was sent"
        assert not stderr, "Some data was printed to stderr"

    async def test_051_qrexec_simple_eof_reverse(
        self,
        testvm1: "AsyncVM",
        service_procs: list[ServiceProc],
    ) -> None:
        """Test for EOF transmission VM->dom0"""

        async def run() -> None:
            p = await testvm1.run(
                "echo test; exec >&-; cat > /dev/null",
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            service_procs.append(p)

            # this will hang on test failure
            assert p.stdin is not None and p.stdout is not None
            assert p.stderr is not None
            stdout = await asyncio.wait_for(p.stdout.read(), timeout=10)

            p.stdin.write(TEST_DATA)
            await p.stdin.drain()
            p.stdin.close()
            assert (
                stdout.strip() == b"test"
            ), "Received data differs from what was expected"
            # this may hang in some buggy cases
            assert not (
                await p.stderr.read()
            ), "Some data was printed to stderr"

            try:
                await asyncio.wait_for(p.wait(), timeout=1)
            except asyncio.TimeoutError:
                pytest.fail(
                    "Timeout, "
                    "probably EOF wasn't transferred from the VM process"
                )

        await testvm1.start()
        await qubes.tests.wait_for_session(testvm1)
        await run()

    async def test_052_qrexec_vm_service_eof(
        self,
        testvm1: "AsyncVM",
        testvm2: "AsyncVM",
    ) -> None:
        """Test for EOF transmission VM(src)->VM(dst)"""

        # here and below one after the other: the Admin API helpers are not
        # thread-safe
        await testvm1.start()
        await testvm2.start()
        await qubes.tests.wait_for_session(testvm1)
        await qubes.tests.wait_for_session(testvm2)
        await qubes.tests.create_remote_file(
            testvm2, "/etc/qubes-rpc/test.EOF", "#!/bin/sh\n/bin/cat\n"
        )

        with qubes.tests.qrexec_policy("test.EOF", testvm1, testvm2):
            try:
                stdout, _ = await asyncio.wait_for(
                    testvm1.run_for_stdio("""\
                        /usr/lib/qubes/qrexec-client-vm {} test.EOF \
                            /bin/sh -c 'echo test; exec >&-; cat >&$SAVED_FD_1'
                    """.format(testvm2.name)),
                    timeout=10,
                )
            except subprocess.CalledProcessError as e:
                pytest.fail(
                    "{} exited with non-zero code {}; stderr: {}".format(
                        e.cmd, e.returncode, e.stderr
                    )
                )
            except asyncio.TimeoutError:
                pytest.fail("Timeout, probably EOF wasn't transferred")

        assert (
            stdout == b"test\n"
        ), "Received data differs from what was expected"

    async def test_053_qrexec_vm_service_eof_reverse(
        self,
        testvm1: "AsyncVM",
        testvm2: "AsyncVM",
    ) -> None:
        """Test for EOF transmission VM(src)<-VM(dst)"""

        await testvm1.start()
        await testvm2.start()
        await qubes.tests.create_remote_file(
            testvm2,
            "/etc/qubes-rpc/test.EOF",
            "#!/bin/sh\necho test; exec >&-; cat >/dev/null",
        )

        with qubes.tests.qrexec_policy("test.EOF", testvm1, testvm2):
            try:
                stdout, _ = await asyncio.wait_for(
                    testvm1.run_for_stdio("""\
                        /usr/lib/qubes/qrexec-client-vm {} test.EOF \
                            /bin/sh -c 'cat >&$SAVED_FD_1'
                        """.format(testvm2.name)),
                    timeout=10,
                )
            except subprocess.CalledProcessError as e:
                pytest.fail(
                    "{} exited with non-zero code {}; stderr: {}".format(
                        e.cmd, e.returncode, e.stderr
                    )
                )
            except asyncio.TimeoutError:
                pytest.fail("Timeout, probably EOF wasn't transferred")

        assert (
            stdout == b"test\n"
        ), "Received data differs from what was expected"

    async def test_055_qrexec_dom0_service_abort(
        self,
        testvm1: "AsyncVM",
        create_local_file: CreateLocalFile,
    ) -> None:
        """
        Test if service abort (by dom0) is properly handled by source VM.

        If "remote" part of the service terminates, the source part should
        properly be notified. This includes closing its stdin (which is
        already checked by test_053_qrexec_vm_service_eof_reverse), but also
        its stdout - otherwise such service might hang on write(2) call.
        """

        await testvm1.start()
        create_local_file("/etc/qubes-rpc/test.Abort", "#!/bin/sh\nsleep 1")

        with qubes.tests.qrexec_policy("test.Abort", testvm1, "dom0"):
            try:
                # two possible exit codes, depending on when exactly dom0
                # service terminates:
                # exit code 141: EPIPE (no buffered data)
                # exit code 1: ECONNRESET (some buffered data remains)
                await asyncio.wait_for(
                    testvm1.run_for_stdio("""\
                        /usr/lib/qubes/qrexec-client-vm dom0 test.Abort \
                            /bin/sh -c 'cat /dev/zero; echo $? >/tmp/exit-code';
                            sleep 1;
                            e=$(cat /tmp/exit-code);
                            test $e -eq 141 -o $e -eq 1"""),
                    timeout=10,
                )
            except subprocess.CalledProcessError as e:
                pytest.fail(
                    "{} exited with non-zero code {}; stderr: {}".format(
                        e.cmd, e.returncode, e.stderr
                    )
                )
            except asyncio.TimeoutError:
                pytest.fail("Timeout, probably stdout wasn't closed")

    async def test_060_qrexec_exit_code_dom0(self, testvm1: "AsyncVM") -> None:
        """Test that dom0 gets the exit code of a command run in a qube."""
        await testvm1.start()
        await testvm1.run_for_stdio("exit 0")
        with pytest.raises(subprocess.CalledProcessError) as e:
            await testvm1.run_for_stdio("exit 3")
        assert e.value.returncode == 3

    async def test_065_qrexec_exit_code_vm(
        self,
        testvm1: "AsyncVM",
        testvm2: "AsyncVM",
    ) -> None:
        """Test that a qube gets the exit code of a service it called in another
        qube.
        """
        await testvm1.start()
        await testvm2.start()

        with qubes.tests.qrexec_policy("test.Retcode", testvm1, testvm2):
            await qubes.tests.create_remote_file(
                testvm2, "/etc/qubes-rpc/test.Retcode", "#!/bin/sh\nexit 0"
            )
            stdout, _ = await testvm1.run_for_stdio(
                """\
                    /usr/lib/qubes/qrexec-client-vm {} test.Retcode;
                        echo $?""".format(testvm2.name),
                stderr=None,
            )
            assert stdout == b"0\n"

            await qubes.tests.create_remote_file(
                testvm2, "/etc/qubes-rpc/test.Retcode", "#!/bin/sh\nexit 3"
            )
            stdout, _ = await testvm1.run_for_stdio(
                """\
                    /usr/lib/qubes/qrexec-client-vm {} test.Retcode;
                        echo $?""".format(testvm2.name),
                stderr=None,
            )
            assert stdout == b"3\n"

    async def test_070_qrexec_vm_simultaneous_write(
        self,
        testvm1: "AsyncVM",
        testvm2: "AsyncVM",
    ) -> None:
        """Test for simultaneous write in VM(src)->VM(dst) connection

        This is regression test for #1347

        Check for deadlock when initially both sides writes a lot of data
        (and not read anything). When one side starts reading, it should
        get the data and the remote side should be possible to write then more.
        There was a bug where remote side was waiting on write(2) and not
        handling anything else.
        """

        await testvm1.start()
        await testvm2.start()

        await qubes.tests.create_remote_file(
            testvm2,
            "/etc/qubes-rpc/test.write",
            """#!/bin/sh\n\
            # first write a lot of data
            dd if=/dev/zero bs=993 count=10000 iflag=fullblock
            # and only then read something
            dd of=/dev/null bs=993 count=10000 iflag=fullblock
            """,
        )

        with qubes.tests.qrexec_policy("test.write", testvm1, testvm2):
            try:
                await asyncio.wait_for(
                    # first write a lot of data to fill all the buffers
                    # then after some time start reading
                    testvm1.run_for_stdio("""\
                        /usr/lib/qubes/qrexec-client-vm {} test.write \
                                /bin/sh -c '
                            dd if=/dev/zero bs=993 count=10000 iflag=fullblock &
                            sleep 1;
                            dd of=/dev/null bs=993 count=10000 iflag=fullblock;
                            wait'
                        """.format(testvm2.name)),
                    timeout=10,
                )
            except subprocess.CalledProcessError as e:
                pytest.fail(
                    "{} exited with non-zero code {}; stderr: {}".format(
                        e.cmd, e.returncode, e.stderr
                    )
                )
            except asyncio.TimeoutError:
                pytest.fail("Timeout, probably deadlock")

    async def test_071_qrexec_dom0_simultaneous_write(
        self,
        testvm2: "AsyncVM",
        service_procs: list[ServiceProc],
    ) -> None:
        """Test for simultaneous write in dom0(src)->VM(dst) connection

        Similar to test_070_qrexec_vm_simultaneous_write, but with dom0
        as a source.
        """

        await testvm2.start()

        await qubes.tests.create_remote_file(
            testvm2,
            "/etc/qubes-rpc/test.write",
            """#!/bin/sh\n\
            # first write a lot of data
            dd if=/dev/zero bs=993 count=10000 iflag=fullblock
            # and only then read something
            dd of=/dev/null bs=993 count=10000 iflag=fullblock
            """,
        )

        # can't use subprocess.PIPE, because asyncio will claim those FDs
        pipe1_r, pipe1_w = os.pipe()
        pipe2_r, pipe2_w = os.pipe()
        try:
            local_proc = await asyncio.create_subprocess_shell(
                # first write a lot of data to fill all the buffers
                "dd if=/dev/zero bs=993 count=10000 iflag=fullblock & "
                # then after some time start reading
                "sleep 1; "
                "dd of=/dev/null bs=993 count=10000 iflag=fullblock; "
                "wait",
                stdin=pipe1_r,
                stdout=pipe2_w,
            )
            service_procs.append(local_proc)

            service_proc = await testvm2.run_service(
                "test.write", stdin=pipe2_r, stdout=pipe1_w, stderr=None
            )
            service_procs.append(service_proc)
        finally:
            os.close(pipe1_r)
            os.close(pipe1_w)
            os.close(pipe2_r)
            os.close(pipe2_w)

        try:
            await asyncio.wait_for(service_proc.wait(), timeout=10)
        except asyncio.TimeoutError:
            pytest.fail("Timeout, probably deadlock")
        else:
            assert service_proc.returncode == 0, "Service call failed"

    async def test_072_qrexec_to_dom0_simultaneous_write(
        self,
        testvm2: "AsyncVM",
        service_procs: list[ServiceProc],
    ) -> None:
        """Test for simultaneous write in dom0(src)<-VM(dst) connection

        Similar to test_071_qrexec_dom0_simultaneous_write, but with dom0
        as a "hanging" side.
        """

        await testvm2.start()

        await qubes.tests.create_remote_file(
            testvm2,
            "/etc/qubes-rpc/test.write",
            """#!/bin/sh\n\
            # first write a lot of data
            dd if=/dev/zero bs=993 count=10000 iflag=fullblock &
            # and only then read something
            dd of=/dev/null bs=993 count=10000 iflag=fullblock
            sleep 1;
            wait
            """,
        )

        # can't use subprocess.PIPE, because asyncio will claim those FDs
        pipe1_r, pipe1_w = os.pipe()
        pipe2_r, pipe2_w = os.pipe()
        try:
            local_proc = await asyncio.create_subprocess_shell(
                # first write a lot of data to fill all the buffers
                "dd if=/dev/zero bs=993 count=10000 iflag=fullblock & "
                # then, only when all written, read something
                "dd of=/dev/null bs=993 count=10000 iflag=fullblock; ",
                stdin=pipe1_r,
                stdout=pipe2_w,
            )
            service_procs.append(local_proc)

            service_proc = await testvm2.run_service(
                "test.write", stdin=pipe2_r, stdout=pipe1_w, stderr=None
            )
            service_procs.append(service_proc)
        finally:
            os.close(pipe1_r)
            os.close(pipe1_w)
            os.close(pipe2_r)
            os.close(pipe2_w)

        try:
            await asyncio.wait_for(service_proc.wait(), timeout=10)
        except asyncio.TimeoutError:
            pytest.fail("Timeout, probably deadlock")
        else:
            assert service_proc.returncode == 0, "Service call failed"

    async def test_080_qrexec_service_argument_allow_default(
        self,
        testvm1: "AsyncVM",
        testvm2: "AsyncVM",
    ) -> None:
        """Qrexec service call with argument"""

        await testvm1.start()
        await testvm2.start()

        await qubes.tests.create_remote_file(
            testvm2,
            "/etc/qubes-rpc/test.Argument",
            '#!/bin/sh\n/usr/bin/printf %s "$1"',
        )
        with qubes.tests.qrexec_policy("test.Argument", testvm1, testvm2):
            stdout, _ = await testvm1.run_for_stdio(
                "/usr/lib/qubes/qrexec-client-vm "
                "{} test.Argument+argument".format(testvm2.name),
                stderr=None,
            )
            assert stdout == b"argument"

    async def test_081_qrexec_service_argument_allow_specific(
        self,
        testvm1: "AsyncVM",
        testvm2: "AsyncVM",
    ) -> None:
        """Qrexec service call with argument - allow only specific value"""

        await testvm1.start()
        await testvm2.start()

        await qubes.tests.create_remote_file(
            testvm2,
            "/etc/qubes-rpc/test.Argument",
            '#!/bin/sh\n/usr/bin/printf %s "$1"',
        )

        with qubes.tests.qrexec_policy(
            "test.Argument", "$anyvm", "$anyvm", False
        ):
            with qubes.tests.qrexec_policy(
                "test.Argument+argument", testvm1.name, testvm2.name
            ):
                stdout, _ = await testvm1.run_for_stdio(
                    "/usr/lib/qubes/qrexec-client-vm "
                    "{} test.Argument+argument".format(testvm2.name),
                    stderr=None,
                )
        assert stdout == b"argument"

    async def test_082_qrexec_service_argument_deny_specific(
        self,
        testvm1: "AsyncVM",
        testvm2: "AsyncVM",
    ) -> None:
        """Qrexec service call with argument - deny specific value"""
        await testvm1.start()
        await testvm2.start()

        await qubes.tests.create_remote_file(
            testvm2,
            "/etc/qubes-rpc/test.Argument",
            '#!/bin/sh\n/usr/bin/printf %s "$1"',
        )
        with qubes.tests.qrexec_policy("test.Argument", "$anyvm", "$anyvm"):
            with qubes.tests.qrexec_policy(
                "test.Argument+argument",
                testvm1,
                testvm2,
                allow=False,
            ):
                try:
                    await testvm1.run_for_stdio(
                        "/usr/lib/qubes/qrexec-client-vm {} "
                        "test.Argument+argument".format(testvm2.name),
                        stderr=None,
                    )
                except subprocess.CalledProcessError:
                    pass
                else:
                    pytest.fail("Service request should be denied")

    async def test_083_qrexec_service_argument_specific_implementation(
        self,
        testvm1: "AsyncVM",
        testvm2: "AsyncVM",
    ) -> None:
        """Qrexec service call with argument - argument specific
        implementatation"""
        await testvm1.start()
        await testvm2.start()

        await qubes.tests.create_remote_file(
            testvm2,
            "/etc/qubes-rpc/test.Argument",
            '#!/bin/sh\n/usr/bin/printf %s "$1"',
        )
        await qubes.tests.create_remote_file(
            testvm2,
            "/etc/qubes-rpc/test.Argument+argument",
            '#!/bin/sh\n/usr/bin/printf "specific: %s" "$1"',
        )

        with qubes.tests.qrexec_policy("test.Argument", testvm1, testvm2):
            stdout, _ = await testvm1.run_for_stdio(
                "/usr/lib/qubes/qrexec-client-vm "
                "{} test.Argument+argument".format(testvm2.name),
                stderr=None,
            )

        assert stdout == b"specific: argument"

    async def test_084_qrexec_service_argument_extra_env(
        self,
        testvm1: "AsyncVM",
        testvm2: "AsyncVM",
    ) -> None:
        """Qrexec service call with argument - extra env variables"""
        await testvm1.start()
        await testvm2.start()

        await qubes.tests.create_remote_file(
            testvm2,
            "/etc/qubes-rpc/test.Argument",
            "#!/bin/sh\n"
            '/usr/bin/printf "%s %s" '
            '"$QREXEC_SERVICE_FULL_NAME" "$QREXEC_SERVICE_ARGUMENT"',
        )

        with qubes.tests.qrexec_policy("test.Argument", testvm1, testvm2):
            stdout, _ = await testvm1.run_for_stdio(
                "/usr/lib/qubes/qrexec-client-vm "
                "{} test.Argument+argument".format(testvm2.name),
                stderr=None,
            )

        assert stdout == b"test.Argument+argument argument"

    async def test_090_qrexec_service_socket_dom0(
        self,
        testvm1: "AsyncVM",
        service_procs: list[ServiceProc],
    ) -> None:
        """Basic test socket services (dom0) - data receive"""
        await testvm1.start()

        service_proc = await asyncio.create_subprocess_shell(
            "socat -u UNIX-LISTEN:/etc/qubes-rpc/test.Socket,mode=666 -",
            stdout=subprocess.PIPE,
            stdin=subprocess.PIPE,
        )
        service_procs.append(service_proc)

        try:
            with qubes.tests.qrexec_policy("test.Socket", testvm1, "@adminvm"):
                _, stderr = await asyncio.wait_for(
                    testvm1.run_for_stdio(
                        "qrexec-client-vm @adminvm test.Socket",
                        input=TEST_DATA,
                    ),
                    timeout=10,
                )
        except subprocess.CalledProcessError as e:
            pytest.fail(
                "{} exited with non-zero code {}; stderr: {}".format(
                    e.cmd, e.returncode, e.stderr
                )
            )
        except asyncio.TimeoutError:
            pytest.fail(
                "service timeout, probably EOF wasn't transferred to the VM"
                " process"
            )

        try:
            service_stdout, service_stderr = await asyncio.wait_for(
                service_proc.communicate(), timeout=10
            )
        except asyncio.TimeoutError:
            pytest.fail(
                "socat timeout, probably EOF wasn't transferred to the VM"
                " process"
            )

        service_descriptor = b"test.Socket+ test-inst-vm1 keyword adminvm\0"
        assert (
            service_stdout == service_descriptor + TEST_DATA
        ), "Received data differs from what was sent"
        assert not stderr, "Some data was printed to stderr"
        assert not service_stderr, "Some data was printed to stderr"

    async def test_091_qrexec_service_socket_dom0_send(
        self,
        testvm1: "AsyncVM",
        service_procs: list[ServiceProc],
        create_local_file: CreateLocalFile,
    ) -> None:
        """Basic test socket services (dom0) - data send"""
        await testvm1.start()

        create_local_file("/tmp/service-input", TEST_DATA.decode())

        service_proc = await asyncio.create_subprocess_shell(
            "socat -u OPEN:/tmp/service-input"
            " UNIX-LISTEN:/etc/qubes-rpc/test.Socket,mode=666"
        )
        service_procs.append(service_proc)

        try:
            with qubes.tests.qrexec_policy("test.Socket", testvm1, "@adminvm"):
                stdout, stderr = await asyncio.wait_for(
                    testvm1.run_for_stdio(
                        "qrexec-client-vm @adminvm test.Socket"
                    ),
                    timeout=10,
                )
        except subprocess.CalledProcessError as e:
            pytest.fail(
                "{} exited with non-zero code {}; stderr: {}".format(
                    e.cmd, e.returncode, e.stderr
                )
            )
        except asyncio.TimeoutError:
            pytest.fail(
                "service timeout, probably EOF wasn't transferred to the VM"
                " process"
            )

        try:
            _, service_stderr = await asyncio.wait_for(
                service_proc.communicate(), timeout=10
            )
        except asyncio.TimeoutError:
            pytest.fail(
                "socat timeout, probably EOF wasn't transferred to the VM"
                " process"
            )

        assert stdout == TEST_DATA, "Received data differs from what was sent"
        assert not stderr, "Some data was printed to stderr"
        assert not service_stderr, "Some data was printed to stderr"

    async def test_092_qrexec_service_socket_dom0_eof_reverse(
        self,
        testvm1: "AsyncVM",
        service_procs: list[ServiceProc],
        create_local_file: CreateLocalFile,
    ) -> None:
        """Test for EOF transmission dom0(socket)->VM"""

        await testvm1.start()

        create_local_file(
            "/tmp/service_script",
            "#!/usr/bin/python3\n"
            "import socket, os, sys, time\n"
            "s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
            "os.umask(0)\n"
            's.bind("/etc/qubes-rpc/test.Socket")\n'
            "s.listen(1)\n"
            "conn, addr = s.accept()\n"
            'conn.send(b"test\\n")\n'
            "conn.shutdown(socket.SHUT_WR)\n"
            # wait longer than the timeout below
            "time.sleep(15)\n",
        )

        service_proc = await asyncio.create_subprocess_shell(
            "python3 /tmp/service_script",
            stdout=subprocess.PIPE,
            stdin=subprocess.PIPE,
        )
        service_procs.append(service_proc)

        try:
            with qubes.tests.qrexec_policy("test.Socket", testvm1, "@adminvm"):
                p = await testvm1.run(
                    "qrexec-client-vm @adminvm test.Socket",
                    stdout=subprocess.PIPE,
                    stdin=subprocess.PIPE,
                    stderr=None,
                )
                service_procs.append(p)

                assert p.stdout is not None
                stdout = await asyncio.wait_for(p.stdout.read(), timeout=10)
        except asyncio.TimeoutError:
            pytest.fail(
                "service timeout, probably EOF wasn't transferred from the VM"
                " process"
            )
        finally:
            with contextlib.suppress(ProcessLookupError):
                p.terminate()
            await p.wait()

        assert (
            stdout == b"test\n"
        ), "Received data differs from what was expected"

    async def test_093_qrexec_service_socket_dom0_eof(
        self,
        testvm1: "AsyncVM",
        service_procs: list[ServiceProc],
        create_local_file: CreateLocalFile,
    ) -> None:
        """Test for EOF transmission VM->dom0(socket)"""

        await testvm1.start()

        create_local_file(
            "/tmp/service_script",
            "#!/usr/bin/python3\n"
            "import socket, os, sys, time\n"
            "s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
            "os.umask(0)\n"
            's.bind("/etc/qubes-rpc/test.Socket")\n'
            "s.listen(1)\n"
            "conn, addr = s.accept()\n"
            "buf = conn.recv(100)\n"
            "sys.stdout.buffer.write(buf)\n"
            "buf = conn.recv(10)\n"
            "sys.stdout.buffer.write(buf)\n"
            "sys.stdout.buffer.flush()\n"
            "os.close(1)\n"
            # wait longer than the timeout below
            "time.sleep(15)\n",
        )

        service_proc = await asyncio.create_subprocess_shell(
            "python3 /tmp/service_script",
            stdout=subprocess.PIPE,
            stdin=subprocess.PIPE,
        )
        service_procs.append(service_proc)

        try:
            with qubes.tests.qrexec_policy("test.Socket", testvm1, "@adminvm"):
                p = await testvm1.run(
                    "qrexec-client-vm @adminvm test.Socket",
                    stdin=subprocess.PIPE,
                    stdout=None,
                    stderr=None,
                )
                service_procs.append(p)

                assert p.stdin is not None and service_proc.stdout is not None
                p.stdin.write(b"test1test2")
                p.stdin.write_eof()

                service_stdout = await asyncio.wait_for(
                    service_proc.stdout.read(), timeout=10
                )
        except asyncio.TimeoutError:
            pytest.fail(
                "service timeout, probably EOF wasn't transferred from the VM"
                " process"
            )
        finally:
            with contextlib.suppress(ProcessLookupError):
                p.terminate()
            await p.wait()

        service_descriptor = b"test.Socket+ test-inst-vm1 keyword adminvm\0"
        assert (
            service_stdout == service_descriptor + b"test1test2"
        ), "Received data differs from what was expected"

    async def test_095_qrexec_service_socket_vm(
        self,
        testvm1: "AsyncVM",
        service_procs: list[ServiceProc],
    ) -> None:
        """Basic test socket services (VM) - receive"""
        await testvm1.start()

        service_proc = await testvm1.run(
            "socat -u UNIX-LISTEN:/etc/qubes-rpc/test.Socket,mode=666 -",
            stdout=subprocess.PIPE,
            stdin=subprocess.PIPE,
            stderr=None,
            user="root",
        )
        service_procs.append(service_proc)

        await _wait_for_socket_setup(testvm1)

        try:
            _, stderr = await asyncio.wait_for(
                testvm1.run_service_for_stdio("test.Socket+", input=TEST_DATA),
                timeout=10,
            )
        except subprocess.CalledProcessError as e:
            pytest.fail(
                "{} exited with non-zero code {}; stderr: {}".format(
                    e.cmd, e.returncode, e.stderr
                )
            )
        except asyncio.TimeoutError:
            pytest.fail(
                "service timeout, probably EOF wasn't transferred to the VM"
                " process"
            )

        try:
            service_stdout, service_stderr = await asyncio.wait_for(
                service_proc.communicate(), timeout=10
            )
        except asyncio.TimeoutError:
            pytest.fail(
                "socat timeout, probably EOF wasn't transferred to the VM"
                " process"
            )

        service_descriptor = b"test.Socket+ dom0\0"
        assert (
            service_stdout == service_descriptor + TEST_DATA
        ), "Received data differs from what was sent"
        assert not stderr, "Some data was printed to stderr"
        assert not service_stderr, "Some data was printed to stderr"

    async def test_096_qrexec_service_socket_vm_send(
        self,
        testvm1: "AsyncVM",
        service_procs: list[ServiceProc],
    ) -> None:
        """Basic test socket services (VM) - send"""
        await testvm1.start()

        await qubes.tests.create_remote_file(
            testvm1, "/tmp/service-input", TEST_DATA.decode()
        )

        service_proc = await testvm1.run(
            "socat -u OPEN:/tmp/service-input"
            " UNIX-LISTEN:/etc/qubes-rpc/test.Socket,mode=666",
            stdin=None,
            stdout=None,
            stderr=None,
            user="root",
        )
        service_procs.append(service_proc)

        await _wait_for_socket_setup(testvm1)

        try:
            stdout, stderr = await asyncio.wait_for(
                testvm1.run_service_for_stdio("test.Socket+"),
                timeout=10,
            )
        except subprocess.CalledProcessError as e:
            pytest.fail(
                "{} exited with non-zero code {}; stderr: {}".format(
                    e.cmd, e.returncode, e.stderr
                )
            )
        except asyncio.TimeoutError:
            pytest.fail(
                "service timeout, probably EOF wasn't transferred to the VM"
                " process"
            )

        try:
            _, service_stderr = await asyncio.wait_for(
                service_proc.communicate(), timeout=10
            )
        except asyncio.TimeoutError:
            pytest.fail(
                "socat timeout, probably EOF wasn't transferred to the VM"
                " process"
            )

        assert stdout == TEST_DATA, "Received data differs from what was sent"
        assert not stderr, "Some data was printed to stderr"
        assert not service_stderr, "Some data was printed to stderr"

    async def test_097_qrexec_service_socket_vm_eof_reverse(
        self,
        testvm1: "AsyncVM",
        service_procs: list[ServiceProc],
    ) -> None:
        """Test for EOF transmission VM(socket)->dom0"""

        await testvm1.start()

        await qubes.tests.create_remote_file(
            testvm1,
            "/tmp/service_script",
            "#!/usr/bin/python3\n"
            "import socket, os, sys, time\n"
            "s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
            "os.umask(0)\n"
            's.bind("/etc/qubes-rpc/test.Socket")\n'
            "s.listen(1)\n"
            "conn, addr = s.accept()\n"
            'conn.send(b"test\\n")\n'
            "conn.shutdown(socket.SHUT_WR)\n"
            # wait longer than the timeout below
            "time.sleep(15)\n",
        )

        service_proc = await testvm1.run(
            "python3 /tmp/service_script",
            stdout=subprocess.PIPE,
            stdin=subprocess.PIPE,
            stderr=None,
            user="root",
        )
        service_procs.append(service_proc)

        await _wait_for_socket_setup(testvm1)

        try:
            p = await testvm1.run_service(
                "test.Socket+",
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=None,
            )
            service_procs.append(p)
            assert p.stdout is not None
            stdout = await asyncio.wait_for(p.stdout.read(), timeout=10)
        except asyncio.TimeoutError:
            p.terminate()
            pytest.fail(
                "service timeout, probably EOF wasn't transferred from the VM"
                " process"
            )
        finally:
            await p.wait()

        assert (
            stdout == b"test\n"
        ), "Received data differs from what was expected"

    async def test_098_qrexec_service_socket_vm_eof(
        self,
        testvm1: "AsyncVM",
        service_procs: list[ServiceProc],
    ) -> None:
        """Test for EOF transmission dom0->VM(socket)"""

        await testvm1.start()

        await qubes.tests.create_remote_file(
            testvm1,
            "/tmp/service_script",
            "#!/usr/bin/python3\n"
            "import socket, os, sys, time\n"
            "s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
            "os.umask(0)\n"
            's.bind("/etc/qubes-rpc/test.Socket")\n'
            "s.listen(1)\n"
            "conn, addr = s.accept()\n"
            "buf = conn.recv(100)\n"
            "sys.stdout.buffer.write(buf)\n"
            "buf = conn.recv(10)\n"
            "sys.stdout.buffer.write(buf)\n"
            "sys.stdout.buffer.flush()\n"
            "os.close(1)\n"
            # wait longer than the timeout below
            "time.sleep(15)\n",
        )

        service_proc = await testvm1.run(
            "python3 /tmp/service_script",
            stdout=subprocess.PIPE,
            stdin=subprocess.PIPE,
            stderr=None,
            user="root",
        )
        service_procs.append(service_proc)

        await _wait_for_socket_setup(testvm1)

        try:
            p = await testvm1.run_service(
                "test.Socket+",
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=None,
            )
            service_procs.append(p)
            assert p.stdin is not None and service_proc.stdout is not None
            p.stdin.write(b"test1test2")
            await asyncio.wait_for(p.stdin.drain(), timeout=10)
            p.stdin.close()

            service_stdout = await asyncio.wait_for(
                service_proc.stdout.read(), timeout=10
            )
        except asyncio.TimeoutError:
            p.terminate()
            pytest.fail(
                "service timeout, probably EOF wasn't transferred to the VM"
                " process"
            )
        finally:
            await p.wait()

        service_descriptor = b"test.Socket+ dom0\0"
        assert (
            service_stdout == service_descriptor + b"test1test2"
        ), "Received data differs from what was expected"

    async def test_100_qrexec_service_force_user(
        self, testvm1: "AsyncVM"
    ) -> None:
        """Test that the force-user setting of a service makes it run as that
        user.
        """
        await testvm1.start()

        await qubes.tests.create_remote_file(
            testvm1,
            "/etc/qubes-rpc/test.User",
            "#!/bin/sh\n/usr/bin/id -u\n",
        )
        await qubes.tests.create_remote_file(
            testvm1,
            "/etc/qubes/rpc-config/test.User",
            "force-user='root'\n",
        )

        stdout, stderr = await testvm1.run_service_for_stdio("test.User")
        assert stdout.strip() == b"0"
        assert stderr.strip() == b""
