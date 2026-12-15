#!/usr/bin/python
# -*- coding: utf-8 -*-
#
# The Qubes OS Project, http://www.qubes-os.org
#
# Copyright (C) 2016 Marek Marczykowski-Górecki
#                                        <marmarek@invisiblethingslab.com>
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
#

"""MIME handler tests, using the system qubesd through the Admin API, with the
admin_app and make_vm fixtures of qubesadmin.tests.integ."""

import asyncio
import re
import shutil
import subprocess
from collections.abc import Iterable
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

import qubes.tests
from qubes.tests.plugin import ServiceProc

if TYPE_CHECKING:
    from qubesadmin.tests.integ import AsyncQubes, AsyncVM, MakeVM

# pylint: disable=redefined-outer-name


class MimeHandlers:
    """The source and target qubes of a test, and its helpers"""

    def __init__(
        self,
        admin_app: "AsyncQubes",
        source_vm: "AsyncVM",
        target_vm: "AsyncVM",
        service_procs: list[ServiceProc],
    ) -> None:
        self.admin_app = admin_app
        self.source_vm = source_vm
        self.target_vm = target_vm
        self.target_vmname = target_vm.name
        self.service_procs = service_procs

    async def get_window_class(self, winid: bytes, dispvm: bool = False) -> str:
        """Return the first WM_CLASS value of the window winid, read in the qube
        that owns it.

        With dispvm, that qube is the disposable named on the window, else the
        target qube.
        """
        vm_winid = subprocess.run(
            ["xprop", "-id", winid, "_QUBES_VMWINDOWID"],
            stdout=subprocess.PIPE,
            check=False,
        ).stdout.decode()
        vm_winid = vm_winid.split("#")[1].strip('\n" ')
        if dispvm:
            vmname = subprocess.run(
                ["xprop", "-id", winid, "_QUBES_VMNAME"],
                stdout=subprocess.PIPE,
                check=False,
            ).stdout.decode()
            vmname = vmname.split("=")[1].strip('\n" ')
            vm = self.admin_app.domains[vmname]
        else:
            vm = self.target_vm
        xprop_output = None
        while xprop_output is None:
            try:
                xprop_output, _ = await vm.run_for_stdio(
                    "xprop -id {} WM_CLASS".format(vm_winid)
                )
            except subprocess.CalledProcessError as e:
                if e.returncode == 127:
                    pytest.skip("xprop not installed")
                pytest.fail(
                    "xprop -id {} WM_CLASS failed: {}".format(
                        vm_winid, e.stderr.decode()
                    )
                )
            if b"not found" in xprop_output:
                # WM_CLASS not set yet, wait a little
                await asyncio.sleep(0.1)
                xprop_output = None

        # output: WM_CLASS(STRING) = "gnome-terminal-server", "Gnome-terminal"
        try:
            window_class = xprop_output.decode()
            window_class = (
                window_class.split("=")[1].split(",")[0].strip('\n" ')
            )
        except IndexError:
            pytest.fail(
                "Unexpected output from xprop: '{}'".format(window_class)
            )

        return window_class

    async def open_file_and_check_viewer(
        self,
        filename: str,
        expected_app_titles: Iterable[str | re.Pattern[str]],
        expected_app_classes: Iterable[str | re.Pattern[str]],
        dispvm: bool = False,
    ) -> None:
        """Open filename from the source qube in the target qube, or in a
        disposable with dispvm, and close the window that shows up.

        Fail the test unless the window title matches one of expected_app_titles
        or its class one of expected_app_classes.
        """
        if dispvm:
            p = await self.source_vm.run(
                "qvm-open-in-dvm {}".format(filename),
                stdin=None,
                stdout=subprocess.PIPE,
                stderr=None,
            )
            vmpattern = "disp[0-9]*"
        else:
            p = await self.source_vm.run(
                "qvm-open-in-vm {} {}".format(self.target_vmname, filename),
                stdin=None,
                stdout=subprocess.PIPE,
                stderr=None,
            )
            vmpattern = self.target_vmname
        self.service_procs.append(p)
        wait_count = 0
        winid = None
        with qubes.tests.qrexec_policy(
            "qubes.OpenInVM", self.source_vm.name, self.target_vmname
        ):
            with qubes.tests.qrexec_policy(
                "qubes.OpenURL", self.source_vm.name, self.target_vmname
            ):
                while True:
                    search = subprocess.run(
                        [
                            "xdotool",
                            "search",
                            "--onlyvisible",
                            "--class",
                            vmpattern,
                        ],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                        check=False,
                    )
                    if search.returncode == 0:
                        winid = search.stdout.strip()
                        # get window title
                        window_title = subprocess.run(
                            ["xdotool", "getwindowname", winid],
                            stdout=subprocess.PIPE,
                            check=False,
                        ).stdout.decode("utf8")
                        window_title = window_title.strip()
                        # ignore LibreOffice splash screen and window with no
                        # title set yet
                        if (
                            window_title
                            and not window_title.startswith("LibreOffice")
                            and not window_title.startswith("NetworkManager")
                            and window_title != "VMapp command"
                        ):
                            break
                    wait_count += 1
                    if wait_count > 100:
                        pytest.fail("Timeout while waiting for editor window")
                    await asyncio.sleep(0.3)

        # get window class
        window_class = await self.get_window_class(winid, dispvm)
        # close the window - we've got the window class, it is no longer needed
        subprocess.check_call(["wmctrl", "-i", "-c", winid])
        # confirm quit for example for Firefox
        await asyncio.sleep(1)
        subprocess.call(
            [
                "xdotool",
                "search",
                "--onlyvisible",
                "--name",
                "Quit",
                "windowfocus",
                "key",
                "Return",
            ]
        )
        try:
            await asyncio.wait_for(p.wait(), 30)
        except asyncio.TimeoutError:
            pytest.fail("qvm-open-in-vm did not exited")
        await qubes.tests.wait_for_window(window_title, show=False)

        def check_matches(obj, patterns):
            return any(
                (
                    pat.search(obj)
                    if isinstance(pat, type(re.compile("")))
                    else pat in obj
                )
                for pat in patterns
            )

        if not check_matches(
            window_title, expected_app_titles
        ) and not check_matches(window_class, expected_app_classes):
            pytest.fail(
                "Opening file {} resulted in window '{} ({})', which is "
                "none of {!r} ({!r})".format(
                    filename,
                    window_title,
                    window_class,
                    expected_app_titles,
                    expected_app_classes,
                )
            )

    async def prepare_txt(self, filename: str) -> None:
        """Write a short text file at filename in the source qube."""
        await self.source_vm.run_for_stdio(
            "cat > {}".format(filename), input=b"This is test\n"
        )

    async def prepare_pdf(self, filename: str) -> None:
        """Make a PDF file at filename in the source qube, or fail the test."""
        await self.prepare_txt("/tmp/source.txt")
        cmd = "gm convert text:/tmp/source.txt {}".format(filename)
        try:
            await self.source_vm.run_for_stdio(cmd)
        except subprocess.CalledProcessError as e:
            pytest.fail("{} failed: {}".format(cmd, e.stderr.decode()))

    async def prepare_doc(self, filename: str) -> None:
        """Make a DOC file at filename in the source qube, or skip the test."""
        await self.prepare_txt("/tmp/source.txt")
        cmd = "unoconv -f doc -o {} /tmp/source.txt".format(filename)
        try:
            await self.source_vm.run_for_stdio(cmd)
        except subprocess.CalledProcessError as e:
            if e.returncode == 127:
                pytest.skip("unoconv not installed")
            pytest.skip("Failed to run '{}': {}".format(cmd, e.stderr.decode()))

    async def prepare_pptx(self, filename: str) -> None:
        """Make a PPTX file at filename in the source qube, or skip the test."""
        await self.prepare_txt("/tmp/source.txt")
        cmd = "unoconv -f pptx -o {} /tmp/source.txt".format(filename)
        try:
            await self.source_vm.run_for_stdio(cmd)
        except subprocess.CalledProcessError as e:
            if e.returncode == 127:
                pytest.skip("unoconv not installed")
            pytest.skip("Failed to run '{}': {}".format(cmd, e.stderr.decode()))

    async def prepare_png(self, filename: str) -> None:
        """Make a PNG file at filename in the source qube, or skip the test."""
        await self.prepare_txt("/tmp/source.txt")
        cmd = "gm convert text:/tmp/source.txt {}".format(filename)
        try:
            await self.source_vm.run_for_stdio(cmd)
        except subprocess.CalledProcessError as e:
            if e.returncode == 127:
                pytest.skip("GraphicsMagick not installed")
            pytest.skip("Failed to run '{}': {}".format(cmd, e.stderr.decode()))

    async def prepare_jpg(self, filename: str) -> None:
        """Make a JPEG file at filename in the source qube, or skip the test."""
        await self.prepare_txt("/tmp/source.txt")
        cmd = "gm convert text:/tmp/source.txt {}".format(filename)
        try:
            await self.source_vm.run_for_stdio(cmd)
        except subprocess.CalledProcessError as e:
            if e.returncode == 127:
                pytest.skip("GraphicsMagick not installed")
            pytest.skip("Failed to run '{}': {}".format(cmd, e.stderr.decode()))


@pytest_asyncio.fixture(loop_scope="session")
async def mime(
    admin_app: "AsyncQubes",
    make_vm: "MakeVM",
    template: str,
    service_procs: list[ServiceProc],
) -> MimeHandlers:
    """Running source and target qubes of the template. The target is the
    default disposable template of the source."""
    if template.startswith("whonix-g") or "minimal" in template:
        pytest.skip("Template {} not supported by this test".format(template))
    source_vm = await make_vm("source", template=template)
    target_vm = await make_vm(
        "target", template=template, template_for_dispvms=True
    )
    source_vm.default_dispvm = target_vm
    # one after the other: the Admin API helpers are not thread-safe
    await source_vm.start()
    await target_vm.start()
    return MimeHandlers(admin_app, source_vm, target_vm, service_procs)


@pytest.mark.skipif(
    not (
        shutil.which("xprop")
        and shutil.which("xdotool")
        and shutil.which("wmctrl")
    ),
    reason="xprop or xdotool or wmctrl not installed",
)
class TC_50_MimeHandlers:
    __test__ = True

    async def test_000_txt(self, mime: MimeHandlers) -> None:
        filename = "/home/user/test_file.txt"
        await mime.prepare_txt(filename)
        await mime.open_file_and_check_viewer(
            filename,
            ["vim", "user@"],
            ["gedit", "emacs", "libreoffice", "gnome-text-editor"],
        )

    async def test_001_pdf(self, mime: MimeHandlers) -> None:
        filename = "/home/user/test_file.pdf"
        await mime.prepare_pdf(filename)
        await mime.open_file_and_check_viewer(filename, [], ["evince"])

    async def test_002_doc(self, mime: MimeHandlers) -> None:
        filename = "/home/user/test_file.doc"
        await mime.prepare_doc(filename)
        await mime.open_file_and_check_viewer(
            filename, [], ["libreoffice", "abiword"]
        )

    async def test_003_pptx(self, mime: MimeHandlers) -> None:
        filename = "/home/user/test_file.pptx"
        await mime.prepare_pptx(filename)
        await mime.open_file_and_check_viewer(filename, [], ["libreoffice"])

    async def test_004_png(self, mime: MimeHandlers) -> None:
        filename = "/home/user/test_file.png"
        await mime.prepare_png(filename)
        await mime.open_file_and_check_viewer(
            filename, [], ["shotwell", "eog", "display"]
        )

    async def test_005_jpg(self, mime: MimeHandlers) -> None:
        filename = "/home/user/test_file.jpg"
        await mime.prepare_jpg(filename)
        await mime.open_file_and_check_viewer(
            filename, [], ["shotwell", "eog", "display"]
        )

    async def test_006_jpeg(self, mime: MimeHandlers) -> None:
        filename = "/home/user/test_file.jpeg"
        await mime.prepare_jpg(filename)
        await mime.open_file_and_check_viewer(
            filename, [], ["shotwell", "eog", "display"]
        )

    async def test_010_url(self, mime: MimeHandlers) -> None:
        await mime.open_file_and_check_viewer(
            "https://www.qubes-os.org/",
            [],
            ["Firefox", "Iceweasel", "Navigator"],
        )

    async def test_100_txt_dispvm(self, mime: MimeHandlers) -> None:
        filename = "/home/user/test_file.txt"
        await mime.prepare_txt(filename)
        await mime.open_file_and_check_viewer(
            filename,
            ["vim", "user@"],
            ["gedit", "emacs", "libreoffice", "gnome-text-editor"],
            dispvm=True,
        )

    async def test_101_pdf_dispvm(self, mime: MimeHandlers) -> None:
        filename = "/home/user/test_file.pdf"
        await mime.prepare_pdf(filename)
        await mime.open_file_and_check_viewer(
            filename, [], ["evince"], dispvm=True
        )

    async def test_102_doc_dispvm(self, mime: MimeHandlers) -> None:
        filename = "/home/user/test_file.doc"
        await mime.prepare_doc(filename)
        await mime.open_file_and_check_viewer(
            filename, [], ["libreoffice", "abiword"], dispvm=True
        )

    async def test_103_pptx_dispvm(self, mime: MimeHandlers) -> None:
        filename = "/home/user/test_file.pptx"
        await mime.prepare_pptx(filename)
        await mime.open_file_and_check_viewer(
            filename, [], ["libreoffice"], dispvm=True
        )

    async def test_104_png_dispvm(self, mime: MimeHandlers) -> None:
        filename = "/home/user/test_file.png"
        await mime.prepare_png(filename)
        await mime.open_file_and_check_viewer(
            filename, [], ["shotwell", "eog", "display"], dispvm=True
        )

    async def test_105_jpg_dispvm(self, mime: MimeHandlers) -> None:
        filename = "/home/user/test_file.jpg"
        await mime.prepare_jpg(filename)
        await mime.open_file_and_check_viewer(
            filename, [], ["shotwell", "eog", "display"], dispvm=True
        )

    async def test_106_jpeg_dispvm(self, mime: MimeHandlers) -> None:
        filename = "/home/user/test_file.jpeg"
        await mime.prepare_jpg(filename)
        await mime.open_file_and_check_viewer(
            filename, [], ["shotwell", "eog", "display"], dispvm=True
        )

    async def test_110_url_dispvm(self, mime: MimeHandlers) -> None:
        await mime.open_file_and_check_viewer(
            "https://www.qubes-os.org/",
            [],
            ["Firefox", "Iceweasel", "Navigator"],
            dispvm=True,
        )
