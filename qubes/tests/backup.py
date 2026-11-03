#
# The Qubes OS Project, https://www.qubes-os.org/
#
# Copyright (C) 2026 Divina Commedia <fishtheclock@gmail.com>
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

import asyncio
import os
import shutil
import tempfile
import unittest.mock

import qubes.backup
import qubes.exc
import qubes.tests


class TC_10_BackupSplitAndSend(qubes.tests.QubesTestCase):
    """Tests for qubes.backup.Backup._split_and_send."""

    def setUp(self):
        super().setUp()
        self.tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmpdir)
        self.backup = qubes.backup.Backup(
            unittest.mock.Mock(), [], passphrase=b"test"
        )
        self.backup.tmpdir = self.tmpdir

    def test_000_scrypt_failure(self):
        """A chunk scrypt failed to write must not be sent."""
        scrypt = unittest.mock.Mock()
        scrypt.returncode = 1
        scrypt.wait = unittest.mock.AsyncMock(return_value=1)
        scrypt.stderr.read = unittest.mock.AsyncMock(
            return_value=b"scrypt: No space left on device\n"
        )
        input_stream = asyncio.StreamReader()
        input_stream.feed_data(b"data")
        input_stream.feed_eof()
        output_queue = asyncio.Queue()
        with unittest.mock.patch(
            "qubes.backup.launch_scrypt",
            unittest.mock.AsyncMock(return_value=scrypt),
        ):
            with self.assertRaisesRegex(
                qubes.exc.QubesException, "No space left on device"
            ):
                self.loop.run_until_complete(
                    self.backup._split_and_send(
                        input_stream,
                        os.path.join(self.tmpdir, "vm1", "private.img"),
                        output_queue,
                    )
                )
        self.assertTrue(output_queue.empty())
