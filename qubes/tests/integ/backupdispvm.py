#
# The Qubes OS Project, https://www.qubes-os.org/
#
# Copyright (C) 2019
#                   Marek Marczykowski-Górecki <marmarek@invisiblethingslab.com>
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

"""Restore in a disposable, with qvm-backup-restore --paranoid-mode. The
backups are made with qubes.backup and the restored qubes checked in the app,
so the tests run a private qubesd with the private_qubesd fixture."""

import asyncio
import tempfile
import unittest.mock
from collections.abc import AsyncIterator, Callable, Sequence

import pytest
import pytest_asyncio

import qubes
import qubes.tests
import qubes.tests.integ.backup
import qubes.vm.appvm
from qubes.tests.plugin import PrivateQubesd
from qubes.vm.appvm import AppVM

# pylint: disable=redefined-outer-name


class RestoreInDispVMEnv(qubes.tests.integ.backup.BackupEnv):
    """A BackupEnv that restores in a disposable. It has a management
    disposable template, mgmt_vm, and a qube to back up to, backupvm."""

    def __init__(
        self,
        qubesd: PrivateQubesd,
        template: str | None = None,
    ) -> None:
        super().__init__(qubesd, template)
        self.mgmt_vm: AppVM
        self.backupvm: AppVM

    async def setup(self) -> None:
        """Do the BackupEnv setup and create the management disposable template
        and backupvm.

        Skip the test when qubesadmin.backup.dispvm is not installed.
        """
        try:
            # pylint: disable=import-outside-toplevel,unused-import
            import qubesadmin.backup.dispvm
        except ImportError:
            pytest.skip("qubesadmin module not installed")
        await super().setup()
        self.mgmt_vm = self.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            label="red",
            name=self.make_vm_name("mgmtvm"),
            template=self.template,
        )
        await self.mgmt_vm.create_on_disk()
        self.mgmt_vm.template_for_dispvms = True
        self.app.management_dispvm = self.mgmt_vm
        self.backupvm = self.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            label="red",
            name=self.make_vm_name("backupvm"),
            template=self.template,
        )
        await self.backupvm.create_on_disk()

    async def restore_backup(  # type: ignore[override]
        self,
        source: str | None = None,
        appvm: str | None = None,
        options: dict[str, object] | None = None,
        expect_errors: Sequence[str] | None = None,
        manipulate_restore_info: (
            Callable[[dict[str, object]], dict[str, object]] | None
        ) = None,
        passphrase: str = "qubes",
    ) -> None:
        """Restore the backup at source, read from appvm, in a disposable, as
        qvm-backup-restore --paranoid-mode does.

        Fail the test on a restore error, with the backup log.
        """
        # pylint: disable=import-outside-toplevel
        import qubesadmin
        import qubesadmin.exc
        from qubesadmin.backup.dispvm import RestoreInDisposableVM

        args = unittest.mock.Mock(
            spec=["app", "appvm", "backup_location", "vms"]
        )
        args.app = qubesadmin.Qubes()
        args.appvm = appvm
        args.backup_location = source
        # XXX FIXME
        args.app.blind_mode = True
        args.vms = []
        args.auto_close = True
        if options:
            # qvm-backup-restore options, like "pool"
            for key, value in options.items():
                setattr(args, key, value)
        with tempfile.NamedTemporaryFile() as pass_file:
            pass_file.file.write(passphrase.encode())
            pass_file.file.flush()
            args.pass_file = pass_file.name
            restore_in_dispvm = RestoreInDisposableVM(args.app, args)
            try:
                backup_log = await asyncio.to_thread(restore_in_dispvm.run)
            except qubesadmin.exc.BackupRestoreError as e:
                pytest.fail(
                    str(e)
                    + " backup log: "
                    + e.backup_log.decode()  # type: ignore[union-attr]
                )
            assert backup_log is not None
            self.app.log.debug(backup_log.decode())


@pytest_asyncio.fixture(loop_scope="session")
async def dispvm_env(
    private_qubesd: PrivateQubesd, template: str
) -> AsyncIterator[RestoreInDispVMEnv]:
    """Private qubesd: a RestoreInDispVMEnv for the template"""
    async with qubes.tests.integ.backup.backup_env_for(
        RestoreInDispVMEnv, private_qubesd, template
    ) as env:
        yield env


class TC_10_RestoreInDispVM:
    """Tests that restore a backup in a disposable."""

    __test__ = True

    async def test_000_basic_backup(
        self, dispvm_env: RestoreInDispVMEnv
    ) -> None:
        """Check that a backup stored in a qube restores the qubes when restored
        in a disposable.
        """
        env = dispvm_env
        await env.backupvm.start()
        await env.backupvm.run_for_stdio("mkdir '/var/tmp/backup directory'")
        vms = await env.create_backup_vms()
        try:
            orig_hashes = await env.vm_checksum(vms)
            vms_info = env.get_vms_info(vms)
            await env.make_backup(
                vms, target="/var/tmp/backup directory", target_vm=env.backupvm
            )
            await env.remove_vms(reversed(vms))
        finally:
            del vms
        backup_path, _ = await env.backupvm.run_for_stdio(
            "ls /var/tmp/backup*/qubes-backup*"
        )
        backup_path = backup_path.decode().strip()
        await env.restore_backup(source=backup_path, appvm=env.backupvm.name)
        await env.assert_correctly_restored(vms_info, orig_hashes)

    async def test_010_restore_to_pool(
        self, dispvm_env: RestoreInDispVMEnv
    ) -> None:
        """Check that restoring in a disposable puts the saved volumes in the
        chosen pool.
        """
        env = dispvm_env
        await env.init_lvm_pool()
        assert env.pool is not None
        await env.backupvm.start()
        await env.backupvm.run_for_stdio("mkdir '/var/tmp/backup directory'")
        vms = await env.create_backup_vms()
        try:
            orig_hashes = await env.vm_checksum(vms)
            vms_info = env.get_vms_info(vms)
            await env.make_backup(
                vms, target="/var/tmp/backup directory", target_vm=env.backupvm
            )
            await env.remove_vms(reversed(vms))
        finally:
            del vms
        backup_path, _ = await env.backupvm.run_for_stdio(
            "ls /var/tmp/backup*/qubes-backup*"
        )
        backup_path = backup_path.decode().strip()
        await env.restore_backup(
            source=backup_path,
            appvm=env.backupvm.name,
            options={"pool": env.pool.name},
        )
        await env.assert_correctly_restored(vms_info, orig_hashes)
        for vm_name in vms_info:
            vm = env.app.domains[vm_name]
            for volume in vm.volumes.values():
                if volume.save_on_stop:
                    assert volume.pool == env.pool.name
