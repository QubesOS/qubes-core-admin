#
# The Qubes OS Project, https://www.qubes-os.org/
#
# Copyright (C) 2014-2015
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
import os
import shutil
import subprocess
from typing import TYPE_CHECKING, TypedDict

import pytest
import pytest_asyncio

import qubes.tests
import qubes.tests.plugin
from qubes.tests.plugin import CreateLocalFile, ServiceProc

if TYPE_CHECKING:
    from qubesadmin.tests.integ import AsyncQubes, AsyncVM, MakeVM

# pylint: disable=redefined-outer-name

needs_xdotool = pytest.mark.skipif(
    not shutil.which("xdotool"), reason="xdotool not installed"
)


class _VMProps(TypedDict, total=False):
    """Extra properties of a test qube, for make_vm"""

    provides_network: bool


def _test_vm_props(template: str) -> _VMProps:
    """Return the properties of the test qubes of a template"""
    if template.startswith("whonix-g"):
        # else Whonix Gateway's error messages interfere with other tests
        return {"provides_network": True}
    return {}


@pytest_asyncio.fixture(loop_scope="session")
async def testvm1(make_vm: "MakeVM", template: str) -> "AsyncVM":
    """Test qube vm1 of the template"""
    return await make_vm("vm1", template=template, **_test_vm_props(template))


@pytest_asyncio.fixture(loop_scope="session")
async def testvm2(make_vm: "MakeVM", template: str) -> "AsyncVM":
    """Test qube vm2 of the template"""
    return await make_vm("vm2", template=template, **_test_vm_props(template))


def require_networking(admin_app: "AsyncQubes") -> None:
    """Skip unless the default netvm is set and running"""
    default_netvm = admin_app.default_netvm
    if default_netvm is None:
        pytest.skip("Default netvm required")
    if not default_netvm.is_running():
        pytest.skip("VM {} required to be running".format(default_netvm.name))


@pytest_asyncio.fixture(loop_scope="session")
async def vm(
    make_vm: "MakeVM",
) -> "AsyncVM":
    """Test qube of the default template"""
    return await make_vm("vm")


class TC_10_Generic:  # pylint: disable=too-few-public-methods
    __test__ = True

    async def test_000_anyvm_deny_dom0(
        self,
        vm: "AsyncVM",
        create_local_file: CreateLocalFile,
    ) -> None:
        """@anyvm in policy should not match dom0"""
        flagfile = "/tmp/test-anyvmdeny-flag"
        if os.path.exists(flagfile):
            os.remove(flagfile)

        create_local_file(
            "/etc/qubes-rpc/test.AnyvmDeny",
            "#!/bin/sh\ntouch {}\necho service output\n".format(flagfile),
        )
        os.chmod("/etc/qubes-rpc/test.AnyvmDeny", 0o755)

        await vm.start()
        stdout = stderr = None
        with qubes.tests.qrexec_policy("test.AnyvmDeny", vm, "@anyvm"):
            try:
                await vm.run_for_stdio(
                    "/usr/lib/qubes/qrexec-client-vm dom0 test.AnyvmDeny"
                )
            except subprocess.CalledProcessError as e:
                stdout = e.output
                stderr = e.stderr
            else:
                pytest.fail(
                    "CalledProcessError not raised: @anyvm matched dom0"
                )
        assert not os.path.exists(flagfile), (
            "Flag file created (service was run) even though should be denied,"
            " qrexec-client-vm output: {} {}".format(stdout, stderr)
        )


class TC_20_NonAudio:
    __test__ = True

    async def test_000_start_shutdown(self, testvm1: "AsyncVM") -> None:
        # TODO: wait_for, timeout
        await testvm1.start()
        assert testvm1.get_power_state() == "Running"
        await qubes.tests.wait_for_session(testvm1)
        await testvm1.shutdown(wait=True)
        assert testvm1.get_power_state() == "Halted"

    @needs_xdotool
    async def test_010_run_xterm(self, testvm1: "AsyncVM") -> None:
        await testvm1.start()
        assert testvm1.get_power_state() == "Running"

        await qubes.tests.wait_for_session(testvm1)
        title = "user@{}".format(testvm1.name)
        p = await testvm1.run(
            f"xterm -xrm 'xterm*allowTitleOps: false' -title {title}",
            stdin=None,
            stdout=None,
            stderr=None,
        )
        try:
            await qubes.tests.wait_for_window(title)

            await asyncio.sleep(0.5)
            subprocess.check_call(
                [
                    "xdotool",
                    "search",
                    "--name",
                    title,
                    "windowactivate",
                    "type",
                    "exit\n",
                ]
            )

            await qubes.tests.wait_for_window(title, show=False)
        finally:
            try:
                p.terminate()
                await p.wait()
            except ProcessLookupError:  # already dead
                pass

    @needs_xdotool
    async def test_011_run_gnome_terminal(
        self, testvm1: "AsyncVM", template: str
    ) -> None:
        if "minimal" in template:
            pytest.skip("Minimal template doesn't have 'gnome-terminal'")
        if "whonix" in template:
            pytest.skip("Whonix template doesn't have 'gnome-terminal'")
        if "xfce" in template:
            pytest.skip("Xfce template doesn't have 'gnome-terminal'")
        if "archlinux" in template:
            pytest.skip("Arch template doesn't have 'gnome-terminal'")
        if "guix" in template:
            pytest.skip("Guix template doesn't have 'gnome-terminal'")
        await testvm1.start()
        assert testvm1.get_power_state() == "Running"
        await qubes.tests.wait_for_session(testvm1)
        p = await testvm1.run(
            "gnome-terminal || ptyxis", stdin=None, stdout=None, stderr=None
        )
        try:
            title = "user@{}".format(testvm1.name)
            if template.count("whonix"):
                title = "user@host"
            await qubes.tests.wait_for_window(title)

            await asyncio.sleep(0.5)
            subprocess.check_call(
                [
                    "xdotool",
                    "search",
                    "--name",
                    title,
                    "windowactivate",
                    "--sync",
                    "type",
                    "exit\n",
                ]
            )

            wait_count = 0
            while (
                subprocess.call(
                    ["xdotool", "search", "--name", title],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.STDOUT,
                )
                == 0
            ):
                wait_count += 1
                if wait_count > 100:
                    pytest.fail(
                        "Timeout while waiting for gnome-terminal/ptyxis "
                        "termination"
                    )
                await asyncio.sleep(0.1)
        finally:
            try:
                p.terminate()
                await p.wait()
            except ProcessLookupError:  # already dead
                pass

    @needs_xdotool
    async def test_012_qubes_desktop_run(
        self,
        testvm1: "AsyncVM",
        template: str,
        service_procs: list[ServiceProc],
    ) -> None:
        await testvm1.start()
        assert testvm1.get_power_state() == "Running"
        xterm_desktop_path = "/usr/share/applications/xterm.desktop"
        # Debian has it different...
        xterm_desktop_path_debian = (
            "/usr/share/applications/debian-xterm.desktop"
        )
        try:
            await testvm1.run_for_stdio(
                "test -r {}".format(xterm_desktop_path_debian)
            )
        except subprocess.CalledProcessError:
            pass
        else:
            xterm_desktop_path = xterm_desktop_path_debian
        await qubes.tests.wait_for_session(testvm1)
        p = await testvm1.run(
            "qubes-desktop-run {}".format(xterm_desktop_path),
            stdin=None,
            stdout=None,
            stderr=None,
        )
        service_procs.append(p)
        title = "user@{}".format(testvm1.name)
        if template.count("whonix"):
            title = "user@host"
        await qubes.tests.wait_for_window(title)

        await asyncio.sleep(0.5)
        subprocess.check_call(
            [
                "xdotool",
                "search",
                "--name",
                title,
                "windowactivate",
                "--sync",
                "type",
                "exit\n",
            ]
        )

        await qubes.tests.wait_for_window(title, show=False)
        try:
            await asyncio.wait_for(p.wait(), 5)
        except asyncio.TimeoutError:
            p.terminate()
            await p.wait()

    async def test_100_qrexec_filecopy(
        self,
        testvm1: "AsyncVM",
        testvm2: "AsyncVM",
    ) -> None:
        # one after the other: the Admin API helpers are not thread-safe
        await testvm1.start()
        await testvm2.start()

        await testvm1.run_for_stdio("cp /etc/passwd /tmp/passwd")
        with qubes.tests.qrexec_policy("qubes.Filecopy", testvm1, testvm2):
            try:
                await testvm1.run_for_stdio(
                    "qvm-copy-to-vm {} /tmp/passwd".format(testvm2.name)
                )
            except subprocess.CalledProcessError as e:
                pytest.fail("qvm-copy-to-vm failed: {}".format(e.stderr))

        try:
            await testvm2.run_for_stdio(
                "diff /etc/passwd /home/user/QubesIncoming/{}/passwd".format(
                    testvm1.name
                )
            )
        except subprocess.CalledProcessError:
            pytest.fail("file differs")

        try:
            await testvm1.run_for_stdio("test -f /tmp/passwd")
        except subprocess.CalledProcessError:
            pytest.fail("source file got removed")

    async def test_101_qrexec_filecopy_with_autostart(
        self,
        testvm1: "AsyncVM",
        testvm2: "AsyncVM",
    ) -> None:
        await testvm1.start()

        with qubes.tests.qrexec_policy("qubes.Filecopy", testvm1, testvm2):
            try:
                await testvm1.run_for_stdio(
                    "qvm-copy-to-vm {} /etc/passwd".format(testvm2.name)
                )
            except subprocess.CalledProcessError as e:
                pytest.fail("qvm-copy-to-vm failed: {}".format(e.stderr))

        assert testvm2.is_running()

        try:
            await testvm2.run_for_stdio(
                "diff /etc/passwd /home/user/QubesIncoming/{}/passwd".format(
                    testvm1.name
                )
            )
        except subprocess.CalledProcessError:
            pytest.fail("file differs")

        try:
            await testvm1.run_for_stdio("test -f /etc/passwd")
        except subprocess.CalledProcessError:
            pytest.fail("source file got removed")

    async def test_105_qrexec_filemove(
        self,
        testvm1: "AsyncVM",
        testvm2: "AsyncVM",
    ) -> None:
        await testvm1.start()
        await testvm2.start()

        await testvm1.run_for_stdio("cp /etc/passwd /tmp/passwd")
        with qubes.tests.qrexec_policy("qubes.Filecopy", testvm1, testvm2):
            try:
                await testvm1.run_for_stdio(
                    "qvm-move-to-vm {} /tmp/passwd".format(testvm2.name)
                )
            except subprocess.CalledProcessError as e:
                pytest.fail("qvm-move-to-vm failed: {}".format(e.stderr))

        try:
            await testvm2.run_for_stdio(
                "diff /etc/passwd /home/user/QubesIncoming/{}/passwd".format(
                    testvm1.name
                )
            )
        except subprocess.CalledProcessError:
            pytest.fail("file differs")

        with pytest.raises(subprocess.CalledProcessError):
            await testvm1.run_for_stdio("test -f /tmp/passwd")

    async def test_110_qrexec_filecopy_deny(
        self,
        testvm1: "AsyncVM",
        testvm2: "AsyncVM",
    ) -> None:
        await testvm1.start()
        await testvm2.start()

        with qubes.tests.qrexec_policy(
            "qubes.Filecopy", testvm1, testvm2, allow=False
        ):
            with pytest.raises(subprocess.CalledProcessError):
                await testvm1.run_for_stdio(
                    "qvm-copy-to-vm {} /etc/passwd".format(testvm2.name)
                )

        with pytest.raises(subprocess.CalledProcessError):
            await testvm1.run_for_stdio(
                "test -d /home/user/QubesIncoming/{}".format(testvm1.name)
            )

    async def test_115_qrexec_filecopy_no_agent(
        self,
        testvm1: "AsyncVM",
        testvm2: "AsyncVM",
        template: str,
    ) -> None:
        # The operation should not hang when qrexec-agent is down on target
        # machine, see QubesOS/qubes-issues#5347.

        await testvm1.start()
        await testvm2.start()

        with qubes.tests.qrexec_policy("qubes.Filecopy", testvm1, testvm2):
            try:
                service_ctl = "herd" if "guix" in template else "systemctl"
                await testvm2.run_for_stdio(
                    f"{service_ctl} stop qubes-qrexec-agent.service",
                    user="root",
                )
            except subprocess.CalledProcessError:
                # A failure is normal here, because we're killing the qrexec
                # process that is handling the command.
                pass

            with pytest.raises(subprocess.CalledProcessError):
                await asyncio.wait_for(
                    testvm1.run_for_stdio(
                        "qvm-copy-to-vm {} /etc/passwd".format(testvm2.name)
                    ),
                    timeout=30,
                )

    @pytest.mark.skip(
        reason="Xen gntalloc driver crashes when page is mapped in the "
        "same domain"
    )
    async def test_120_qrexec_filecopy_self(self, testvm1: "AsyncVM") -> None:
        await testvm1.start()
        with qubes.tests.qrexec_policy(
            "qubes.Filecopy", testvm1.name, testvm1.name
        ):
            try:
                await testvm1.run_for_stdio(
                    "qvm-copy-to-vm %s /etc/passwd" % testvm1.name
                )
            except subprocess.CalledProcessError as e:
                pytest.fail("qvm-copy-to-vm failed: %s" % e.stderr)
        try:
            await testvm1.run_for_stdio(
                "diff /etc/passwd /home/user/QubesIncoming/{}/passwd".format(
                    testvm1.name
                )
            )
        except subprocess.CalledProcessError:
            pytest.fail("file differs")

    @needs_xdotool
    async def test_130_qrexec_filemove_disk_full(
        self,
        testvm1: "AsyncVM",
        testvm2: "AsyncVM",
    ) -> None:
        await testvm1.start()
        await testvm2.start()

        await qubes.tests.wait_for_session(testvm1)

        # Prepare test file
        await testvm1.run_for_stdio(
            "yes teststring | dd of=/tmp/testfile bs=1M count=50 "
            "iflag=fullblock"
        )

        # Prepare target directory with limited size
        await testvm2.run_for_stdio(
            "mkdir -p /home/user/QubesIncoming && "
            "chown user /home/user/QubesIncoming && "
            "mount -t tmpfs none /home/user/QubesIncoming -o size=48M",
            user="root",
        )

        with qubes.tests.qrexec_policy("qubes.Filecopy", testvm1, testvm2):
            p = await testvm1.run(
                "qvm-move-to-vm {} /tmp/testfile".format(testvm2.name),
                stdin=None,
                stdout=None,
                stderr=None,
            )

            await p.wait()
            assert p.returncode != 0

        # the file shouldn't be removed in source vm
        await testvm1.run_for_stdio("test -f /tmp/testfile")

    async def test_140_qrexec_filecopy_unsafe_name(
        self,
        testvm1: "AsyncVM",
        testvm2: "AsyncVM",
    ) -> None:
        await testvm1.start()
        await testvm2.start()

        # emoji are "unsafe"
        name = "test-\U0001f605"
        await testvm1.run_for_stdio(f"cp /etc/passwd /tmp/{name}")
        with qubes.tests.qrexec_policy(
            "qubes.Filecopy+", testvm1, testvm2
        ), qubes.tests.qrexec_policy(
            "qubes.Filecopy+allow-all-names",
            testvm1,
            testvm2,
            allow=False,
        ):
            with pytest.raises(subprocess.CalledProcessError):
                await testvm1.run_for_stdio(
                    f"qvm-copy-to-vm {testvm2!s} /tmp/{name}"
                )

        try:
            await testvm2.run_for_stdio(
                f"! test -e /home/user/QubesIncoming/{testvm1!s}/{name}"
            )
        except subprocess.CalledProcessError:
            pytest.fail('file with "unsafe" name was copied')

        # try again with changed policy
        with qubes.tests.qrexec_policy("qubes.Filecopy", testvm1, testvm2):
            try:
                await testvm1.run_for_stdio(
                    f"qvm-copy-to-vm {testvm2!s} /tmp/{name}"
                )
            except subprocess.CalledProcessError as e:
                pytest.fail(f"qvm-copy-to-vm failed: {e.stderr}")

        try:
            await testvm2.run_for_stdio(
                f"diff /etc/passwd /home/user/QubesIncoming/{testvm1!s}/{name}"
            )
        except subprocess.CalledProcessError:
            pytest.fail("file differs")

        try:
            await testvm1.run_for_stdio(f"test -f /tmp/{name}")
        except subprocess.CalledProcessError:
            pytest.fail("source file got removed")

    async def test_141_qrexec_filecopy_unsafe_symlink(
        self,
        testvm1: "AsyncVM",
        testvm2: "AsyncVM",
    ) -> None:
        await testvm1.start()
        await testvm2.start()

        # symlinks are not allowed in either mode
        name = "test"
        await testvm1.run_for_stdio(f"ln -s /etc/passwd /tmp/{name}")
        await testvm1.run_for_stdio(f"ln -s ../etc/passwd /tmp/{name}2")
        with qubes.tests.qrexec_policy("qubes.Filecopy", testvm1, testvm2):
            with pytest.raises(subprocess.CalledProcessError):
                await testvm1.run_for_stdio(
                    f"qvm-copy-to-vm {testvm2!s} /tmp/{name}"
                )
            with pytest.raises(subprocess.CalledProcessError):
                await testvm1.run_for_stdio(
                    f"qvm-copy-to-vm {testvm2!s} /tmp/{name}2"
                )

        try:
            await testvm2.run_for_stdio(
                f"! test -e /home/user/QubesIncoming/{testvm1!s}/{name}"
            )
            await testvm2.run_for_stdio(
                f"! test -e /home/user/QubesIncoming/{testvm1!s}/{name}2"
            )
        except subprocess.CalledProcessError:
            pytest.fail('file with "unsafe" symlink was copied')

    async def test_200_timezone(
        self, testvm1: "AsyncVM", template: str
    ) -> None:
        """Test whether timezone setting is properly propagated to the VM"""
        if "whonix" in template:
            pytest.skip("Timezone propagation disabled on Whonix templates")

        await testvm1.start()
        vm_tz, _ = await testvm1.run_for_stdio("date +%Z")
        dom0_tz = subprocess.check_output(["date", "+%Z"])
        assert vm_tz.strip() == dom0_tz.strip()

        # Check if reverting back to UTC works
        vm_tz, _ = await testvm1.run_for_stdio("TZ=UTC date +%Z")
        assert vm_tz.strip() == b"UTC"

    # admin_app puts the clockvm back after the test
    @pytest.mark.usefixtures("allow_global_changes")
    async def test_210_time_sync(
        self,
        admin_app: "AsyncQubes",
        testvm1: "AsyncVM",
        testvm2: "AsyncVM",
        template: str,
    ) -> None:
        """Test time synchronization mechanism"""
        require_networking(admin_app)
        if template.startswith("whonix-"):
            pytest.skip("qvm-sync-clock disabled for Whonix VMs")
        await testvm1.start()
        await testvm2.start()
        start_time = subprocess.check_output(["date", "-u", "+%s"])

        try:
            admin_app.clockvm = testvm1
            # break vm and dom0 time, to check if qvm-sync-clock would fix it
            subprocess.check_call(
                ["sudo", "date", "-s", "2001-01-01T12:34:56"],
                stdout=subprocess.DEVNULL,
            )
            await testvm2.run_for_stdio(
                "date -s 2001-01-01T12:34:56", user="root"
            )

            await testvm2.run_for_stdio("qvm-sync-clock", user="root")

            p = await asyncio.create_subprocess_exec(
                "sudo", "qvm-sync-clock", stdout=asyncio.subprocess.DEVNULL
            )
            await p.wait()
            assert p.returncode == 0
            vm_time, _ = await testvm2.run_for_stdio("date -u +%s")
            # get current time
            current_time, _ = await testvm1.run_for_stdio("date -u +%s")
            assert abs(int(vm_time) - int(current_time)) <= 30

            dom0_time = subprocess.check_output(["date", "-u", "+%s"])
            assert abs(int(dom0_time) - int(current_time)) <= 30

        except BaseException:
            # reset time to some approximation of the real time
            subprocess.run(
                ["sudo", "date", "-u", "-s", "@" + start_time.decode()],
                check=False,
            )
            raise

    async def test_250_resize_private_img(self, testvm1: "AsyncVM") -> None:
        """
        Test private.img resize, both offline and online
        :return:
        """
        # First offline test
        await asyncio.to_thread(testvm1.volumes["private"].resize, 4 * 1024**3)
        await testvm1.start()
        df_cmd = (
            "( df --output=size /rw || df /rw | awk '{print $2}' )|tail -n 1"
        )
        # new_size in 1k-blocks
        new_size, _ = await testvm1.run_for_stdio(df_cmd)
        # some safety margin for FS metadata
        assert int(new_size.strip()) > 3.8 * 1024**2
        # Then online test
        await asyncio.to_thread(testvm1.volumes["private"].resize, 6 * 1024**3)
        # new_size in 1k-blocks
        new_size, _ = await testvm1.run_for_stdio(df_cmd)
        # some safety margin for FS metadata
        assert int(new_size.strip()) > 5.7 * 1024**2

    @needs_xdotool
    async def test_300_bug_1028_gui_memory_pinning(
        self,
        request: pytest.FixtureRequest,
        testvm1: "AsyncVM",
        template: str,
        service_procs: list[ServiceProc],
    ) -> None:
        """
        If VM window composition buffers are relocated in memory, GUI will
        still use old pointers and will display old pages
        :return:
        """
        testvm1.memory = 800
        testvm1.maxmem = 800

        # exclude from memory balancing
        testvm1.features["service.meminfo-writer"] = False
        # prevent Whonix startup notifications from interfering
        testvm1.features["service.whonix-tor-disable"] = True
        await testvm1.start()
        # avoid whonix wizard showing up
        if "whonix" in template:
            await testvm1.run_for_stdio(
                "touch /var/lib/whonix/do_once/whonixsetup.done",
                user="root",
            )
        await qubes.tests.wait_for_session(testvm1)

        # and allow large map count
        service_procs.append(
            await testvm1.run(
                "echo 256000 > /proc/sys/vm/max_map_count",
                user="root",
                stdin=None,
                stdout=None,
                stderr=None,
            )
        )

        allocator_c = """
#include <sys/mman.h>
#include <stdlib.h>
#include <stdio.h>

int main(int argc, char **argv) {
    int total_pages;
    char *addr, *iter;

    total_pages = atoi(argv[1]);
    addr = mmap(NULL, total_pages * 0x1000, PROT_READ | PROT_WRITE,
        MAP_ANONYMOUS | MAP_PRIVATE | MAP_POPULATE, -1, 0);
    if (addr == MAP_FAILED) {
        perror("mmap");
        exit(1);
    }

    printf("Stage1\\n");
    fflush(stdout);
    getchar();
    for (iter = addr; iter < addr + total_pages*0x1000; iter += 0x2000) {
        if (mlock(iter, 0x1000) == -1) {
            perror("mlock");
            fprintf(stderr, "%d of %d\\n", (iter-addr)/0x1000, total_pages);
            exit(1);
        }
    }

    printf("Stage2\\n");
    fflush(stdout);
    for (iter = addr+0x1000; iter < addr + total_pages*0x1000; iter += 0x2000) {
        if (munmap(iter, 0x1000) == -1) {
            perror(\"munmap\");
            exit(1);
        }
    }

    printf("Stage3\\n");
    fflush(stdout);
    fclose(stdout);
    getchar();

    return 0;
}
"""

        await testvm1.run_for_stdio(
            "cat > allocator.c", input=allocator_c.encode()
        )

        try:
            await testvm1.run_for_stdio("gcc allocator.c -o allocator")
        except subprocess.CalledProcessError as e:
            pytest.skip("allocator compile failed: {}".format(e.stderr))

        # drop caches to have even more memory pressure
        await testvm1.run_for_stdio(
            "echo 3 > /proc/sys/vm/drop_caches", user="root"
        )

        # now fragment all free memory
        stdout, _ = await testvm1.run_for_stdio(
            "grep ^MemFree: /proc/meminfo|awk '{print $2}'"
        )
        memory_pages = int(stdout) // 4  # 4k pages

        alloc1 = await testvm1.run(
            "ulimit -l unlimited; exec /home/user/allocator {}".format(
                memory_pages
            ),
            user="root",
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        service_procs.append(alloc1)
        assert alloc1.stdin is not None
        assert alloc1.stdout is not None
        assert alloc1.stderr is not None

        # wait for memory being allocated; can't use just .read(), because EOF
        # passing is unreliable while the process is still running
        alloc1.stdin.write(b"\n")
        await alloc1.stdin.drain()
        try:
            alloc_out = await alloc1.stdout.readexactly(
                len("Stage1\nStage2\nStage3\n")
            )
        except asyncio.IncompleteReadError as e:
            alloc_out = e.partial

        if b"Stage3" not in alloc_out:
            # read stderr only in case of failed assert (), but still have nice
            # failure message (don't use self.fail() directly)
            #
            # stderr isn't always read, because on not-failed run, the process
            # is still running, so stderr.read() will wait (indefinitely).
            assert b"Stage3" in alloc_out, await alloc1.stderr.read()

        # now, launch some window - it should get fragmented composition buffer
        # it is important to have some changing content there, to generate
        # content update events (aka damage notify)
        proc = await testvm1.run(
            "xterm -maximized -e top -d 5",
            stdin=None,
            stdout=None,
            stderr=None,
        )
        service_procs.append(proc)

        if proc.returncode is not None:
            pytest.fail("xterm failed to start")
        # get window ID
        winid = await qubes.tests.wait_for_window(
            testvm1.name + ":xterm", search_class=True
        )
        assert winid is not None
        xprop = await asyncio.to_thread(
            subprocess.check_output,
            ["xprop", "-notype", "-id", winid, "_QUBES_VMWINDOWID"],
        )
        vm_winid = xprop.decode().strip().split(" ")[4]

        # now free the fragmented memory and trigger compaction
        alloc1.stdin.write(b"\n")
        await alloc1.stdin.drain()
        await alloc1.wait()
        await testvm1.run_for_stdio(
            "echo 1 > /proc/sys/vm/compact_memory", user="root"
        )

        # now window may be already "broken"; to be sure, allocate (=zero)
        # some memory
        alloc2 = await testvm1.run(
            "ulimit -l unlimited; /home/user/allocator {}".format(memory_pages),
            user="root",
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=None,
        )
        service_procs.append(alloc2)
        assert alloc2.stdout is not None
        await alloc2.stdout.read(len("Stage1\n"))

        # wait for damage notify - top updates every 5 sec
        await asyncio.sleep(6)

        # stop changing the window content
        subprocess.check_call(["xdotool", "key", "--window", winid, "d"])

        # now take screenshot of the window, from dom0 and VM
        # choose pnm format, as it doesn't have any useless metadata - easy
        # to compare
        vm_image, _ = await testvm1.run_for_stdio(
            "gm import -window {} rgba:-".format(vm_winid)
        )

        dom0_image = await asyncio.to_thread(
            subprocess.check_output,
            ["gm", "import", "-window", winid, "rgba:-"],
        )

        alloc2.terminate()
        await alloc2.wait()
        proc.terminate()
        await proc.wait()

        if vm_image != dom0_image:
            test_id = qubes.tests.plugin.legacy_test_name(request.node)
            file_basename = f"/tmp/window-dump-{test_id}-"
            with open(file_basename + "vm", "wb") as file:
                file.write(vm_image)
            with open(file_basename + "dom0", "wb") as file:
                file.write(dom0_image)
            pytest.fail(
                "Dom0 window doesn't match VM window content, saved to "
                f"{file_basename}*"
            )

    @needs_xdotool
    async def test_400_long_window_title(self, testvm1: "AsyncVM") -> None:
        await self._test_400_long_window_title(testvm1, False)

    async def test_401_long_window_title_utf8(self, testvm1: "AsyncVM") -> None:
        await self._test_400_long_window_title(testvm1, True)

    @staticmethod
    async def get_full_title(title: str) -> str:
        title_part = title[:32]
        await qubes.tests.wait_for_window(title_part)
        await asyncio.sleep(0.5)
        output = subprocess.check_output(
            [
                "xdotool",
                "search",
                "--name",
                title_part,
                "getwindowname",
            ]
        )
        return output.decode().strip()

    async def _test_400_long_window_title(
        self, testvm1: "AsyncVM", utf8: bool = False
    ) -> None:
        if utf8:
            testvm1.features["gui-allow-utf8-titles"] = "1"
        else:
            # don't rely on global default
            testvm1.features["gui-allow-utf8-titles"] = ""
        await testvm1.start()
        await qubes.tests.wait_for_session(testvm1)
        title = "B" * 120
        p = await testvm1.run(
            f"zenity --title={title} --info",
            stdin=None,
            stdout=None,
            stderr=None,
        )
        try:
            dom0_title = await self.get_full_title(title)
            assert dom0_title == title
        finally:
            try:
                p.terminate()
                await p.wait()
            except ProcessLookupError:  # already dead
                pass

        title = "A" * 128
        if utf8:
            truncated_title = title[:124] + "…"
        else:
            truncated_title = title[:124] + "..."
        p = await testvm1.run(
            f"zenity --title={title} --info",
            stdin=None,
            stdout=None,
            stderr=None,
        )
        try:
            dom0_title = await self.get_full_title(title)
            assert dom0_title == truncated_title
        finally:
            try:
                p.terminate()
                await p.wait()
            except ProcessLookupError:  # already dead
                pass

    async def test_500_gui_agent_env_sync(
        self, admin_app: "AsyncQubes", template: str
    ) -> None:
        # Create a StandaloneVM so changes made to it will survive a reboot
        name = qubes.tests.VMPREFIX + "envsync"
        await asyncio.to_thread(
            admin_app.app.clone_vm, template, name, new_cls="StandaloneVM"
        )
        env_sync_vm = admin_app.domains[name]
        # like make_vm: keep its logs after its removal
        env_sync_vm.features["no-logs-cleanup"] = True
        env_sync_vm.provides_network = True

        # Create a user environment generator and profile script that will
        # both modify the same environment variable
        await env_sync_vm.start()
        assert env_sync_vm.get_power_state() == "Running"
        await qubes.tests.wait_for_session(env_sync_vm)

        try:
            await env_sync_vm.run_for_stdio(
                "printf '%s\\n' "
                + "'#!/bin/bash' "
                + "'echo QUBES_ENV_TEST=first' "
                + "| tee "
                + "/usr/lib/systemd/user-environment-generators/90-test",
                user="root",
            )
        except subprocess.CalledProcessError:
            pytest.fail("cannot create user environment generator")

        try:
            await env_sync_vm.run_for_stdio(
                "printf '%s\\n' "
                + "'#!/bin/bash' "
                + "'QUBES_ENV_TEST=\"${QUBES_ENV_TEST}:second\"' "
                + "'export QUBES_ENV_TEST' "
                + "| tee /etc/profile.d/ztest.sh",
                user="root",
            )
        except subprocess.CalledProcessError:
            pytest.fail("cannot create profile.d script")

        try:
            await env_sync_vm.run_for_stdio(
                "chmod +x "
                + "/usr/lib/systemd/user-environment-generators/90-test "
                + "/etc/profile.d/ztest.sh",
                user="root",
            )
        except subprocess.CalledProcessError:
            pytest.fail("cannot mark scripts executable")

        await env_sync_vm.shutdown(wait=True)
        assert env_sync_vm.get_power_state() == "Halted"

        # Get the value of QUBES_ENV_TEST from a user session and ensure it is
        # equal to 'first:second', indicating that the environment has been
        # synced from systemd into the session
        await env_sync_vm.start()
        assert env_sync_vm.get_power_state() == "Running"
        await qubes.tests.wait_for_session(env_sync_vm)

        try:
            stdout, _ = await env_sync_vm.run_for_stdio(
                'printf "%s" "$QUBES_ENV_TEST"'
            )
        except subprocess.CalledProcessError as e:
            pytest.fail(
                "could not get value of QUBES_ENV_TEST variable: {}".format(
                    e.stderr
                )
            )
        if stdout != b"first:second":
            pytest.fail(
                "unexpected QUBES_ENV_TEST value from session, "
                + 'got "{!r}", expected "b\'first:second\'"'.format(stdout)
            )

        ## Make sure the systemd user manager has the variable set properly too
        try:
            stdout, _ = await env_sync_vm.run_for_stdio(
                "systemctl --user show-environment "
                + "| grep '^QUBES_ENV_TEST=' "
                + "| cut -d'=' -f2"
                + "| tr -d '\\n'"
            )
        except subprocess.CalledProcessError as e:
            pytest.fail(
                "could not get value of QUBES_ENV_TEST from systemd user "
                + "manager: {}".format(e.stderr)
            )
        if stdout != b"first:second":
            pytest.fail(
                "unexpected QUBES_ENV_TEST value from systemd user manager, "
                + 'got "{!r}", expected "b\'first:second\'"'.format(stdout)
            )
