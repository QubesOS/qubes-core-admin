# -*- encoding: utf-8 -*-
#
# The Qubes OS Project, http://www.qubes-os.org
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

import qubes.api.admin
import qubes.exc
import qubes.tests.api_admin


class TC_00_BackupRestore(qubes.tests.api_admin.AdminAPITestCase):
    def setUp(self):
        super().setUp()
        self.app.add_new_vm(
            "AppVM",
            label="red",
            name="disp-backup-restore",
            template="test-template",
        ).tags.add("backup-restore-mgmt")
        self.app.add_new_vm(
            "AppVM",
            label="red",
            name="work-dvm",
            template="test-template",
            template_for_dispvms=True,
        )
        self.app.add_new_vm(
            "AppVM",
            label="red",
            name="restored-dvm",
            template="test-template",
            template_for_dispvms=True,
        ).tags.add("backup-restore-in-progress")
        self.app.add_new_vm(
            "AppVM", label="red", name="test-mgmt", template="test-template"
        )
        self.vm.tags.add("backup-restore-in-progress")

    def set_default_dispvm(self, src, value):
        mgmt_obj = qubes.api.admin.QubesAdminAPI(
            self.app,
            src,
            b"admin.vm.property.Set",
            b"test-vm1",
            b"default_dispvm",
        )
        return self.loop.run_until_complete(
            mgmt_obj.execute(untrusted_payload=value)
        )

    def test_000_restore_dvm_cannot_use_existing_dvm(self):
        with self.assertRaises(qubes.exc.PermissionDenied):
            self.set_default_dispvm(b"disp-backup-restore", b"work-dvm")
        self.assertTrue(self.vm.property_is_default("default_dispvm"))

    def test_001_restore_dvm_can_use_restored_dvm(self):
        self.set_default_dispvm(b"disp-backup-restore", b"restored-dvm")
        self.assertEqual(self.vm.default_dispvm.name, "restored-dvm")
        self.set_default_dispvm(b"disp-backup-restore", b"")
        self.assertIsNone(self.vm.default_dispvm)
        with self.assertRaises(qubes.exc.QubesPropertyValueError):
            self.set_default_dispvm(b"disp-backup-restore", b"no-such-dvm")

    def test_002_other_callers_unaffected(self):
        for caller in (b"dom0", b"test-mgmt"):
            with self.subTest(caller=caller):
                self.set_default_dispvm(caller, b"work-dvm")
                self.assertEqual(self.vm.default_dispvm.name, "work-dvm")
                self.set_default_dispvm(caller, b"")
                self.assertIsNone(self.vm.default_dispvm)
