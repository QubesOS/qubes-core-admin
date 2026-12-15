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

"""Backup and restore tests. They make backups with qubes.backup and check the
restored qubes in the app, so they run a private qubesd with the private_qubesd
fixture. The restore goes through the Admin API of that qubesd."""

import asyncio
import contextlib
import functools
import grp
import hashlib
import logging
import multiprocessing
import os
import pwd
import shutil
from collections.abc import AsyncIterator, Callable, Iterable, Sequence
from typing import TYPE_CHECKING, TypedDict, TypeVar

import pytest
import pytest_asyncio

import qubes
import qubes.backup
import qubes.exc
import qubes.storage.lvm
import qubes.tests
import qubes.tests.storage_lvm
import qubes.utils
import qubes.vm
import qubes.vm.appvm
import qubes.vm.qubesvm
import qubes.vm.standalonevm
import qubes.vm.templatevm
from qubes.tests.plugin import PrivateQubesd
from qubes.vm.appvm import AppVM
from qubes.vm.qubesvm import QubesVM

if TYPE_CHECKING:
    from qubes.storage import Pool

# pylint: disable=redefined-outer-name

skip_unless_lvm_pool_exists = pytest.mark.skipif(
    not qubes.tests.storage_lvm.lvm_pool_exists(
        *qubes.tests.storage_lvm.DEFAULT_LVM_POOL.split("/", 1)
    ),
    reason="LVM thin pool {!r} does not exist".format(
        qubes.tests.storage_lvm.DEFAULT_LVM_POOL
    ),
)


class BackupErrorHandler(logging.Handler):
    """Put the messages of the log records in errors_queue"""

    def __init__(
        self,
        errors_queue: "multiprocessing.Queue[str]",
        level: int = logging.NOTSET,
    ) -> None:
        super().__init__(level)
        self.errors_queue = errors_queue

    def emit(self, record: logging.LogRecord) -> None:
        """Put the message of the log record in the errors queue."""
        self.errors_queue.put(record.getMessage())


class VMInfo(TypedDict):
    """What BackupEnv.get_vms_info() saves of a qube"""

    properties: dict[str, str]
    default: dict[str, bool]
    features: dict[str, str]
    devices: dict[str, dict[str, object]]


class BackupEnv:
    """What the backup tests work on, in a private qubesd: the backup
    directory, the restore errors logged by qubesadmin and the helpers"""

    def __init__(
        self,
        qubesd: PrivateQubesd,
        template: str | None = None,
    ) -> None:
        self.qubesd = qubesd
        self.app = qubesd.app
        self.log = qubesd.log
        self.template = template
        self.error_detected: "multiprocessing.Queue[str]"
        self.error_handler: BackupErrorHandler
        self.backupdir: str
        self.pool: "Pool | None" = None
        self.created_pool = False
        # like unittest: no tearDown() after a failed setUp()
        self.setup_done = False
        self._cleanups = contextlib.ExitStack()

    def make_vm_name(self, name: str) -> str:
        """Return name with the prefix of test qubes."""
        return self.qubesd.make_vm_name(name)

    async def setup(self) -> None:
        """Set the default template, create an empty backup directory and
        collect the warnings logged by qubesadmin.backup.
        """
        self.qubesd.init_default_template(self.template)
        # it sets the "fork" start method, before the queue picks one
        with contextlib.suppress(ImportError):
            # pylint: disable=import-outside-toplevel,unused-import
            import qubesadmin.backup.restore
        self.error_detected = multiprocessing.Queue()
        self._cleanups.callback(self._close_error_queue)

        self.log.debug("Creating backupvm")

        self.backupdir = os.path.join(os.environ["HOME"], "test-backup")
        if os.path.exists(self.backupdir):
            shutil.rmtree(self.backupdir)
        os.mkdir(self.backupdir)
        # a test may point backupdir somewhere else
        self._cleanups.callback(lambda: shutil.rmtree(self.backupdir))

        self.error_handler = BackupErrorHandler(
            self.error_detected, level=logging.WARNING
        )
        backup_log = logging.getLogger("qubesadmin.backup")
        backup_log.addHandler(self.error_handler)
        self._cleanups.callback(backup_log.removeHandler, self.error_handler)

    def _close_error_queue(self) -> None:
        """Close the errors queue and wait for its feeder thread to end."""
        self.error_detected.close()
        self.error_detected.join_thread()

    async def teardown(self) -> None:
        """Remove the backup directory and the log handler, and close the errors
        queue.
        """
        self._cleanups.close()

    def find_pool(self, volume_group: str, thin_pool: str) -> "Pool | None":
        """Returns the pool matching the specified ``volume_group`` &
        ``thin_pool``, or None.
        """
        pools = [
            p
            for p in self.app.pools
            if issubclass(p.__class__, qubes.storage.lvm.ThinPool)
        ]
        for pool in pools:
            if (
                pool.volume_group == volume_group
                and pool.thin_pool == thin_pool
            ):
                return pool
        return None

    async def init_lvm_pool(self) -> None:
        """Set pool to the default LVM thin pool, like
        SystemTestCase.init_lvm_pool(). Skip the test without it."""
        volume_group, thin_pool = qubes.tests.DEFAULT_LVM_POOL.split("/", 1)
        path = "/dev/mapper/{!s}-{!s}".format(
            volume_group, thin_pool.replace("-", "--")
        )
        if not os.path.exists(path):
            pytest.skip(
                "LVM thin pool {!r} does not exist".format(
                    qubes.tests.DEFAULT_LVM_POOL
                )
            )
        self.pool = self.find_pool(volume_group, thin_pool)
        if not self.pool:
            self.pool = await self.app.add_pool(**qubes.tests.POOL_CONF)
            self.created_pool = True

    def fill_image(self, path, size=None, sparse=False):
        """Write size bytes of data to the file at path, or rewrite all of it
        when size is None.

        With sparse, skip every other block so the file gets holes.
        """
        block_size = 4096

        self.log.debug("Filling %s", path)
        mode = "rb+" if os.path.exists(path) else "wb+"
        with open(path, mode) as file:
            if size is None:
                file.seek(0, 2)
                size = file.tell()
            file.seek(0)

            for _ in range(int(size / block_size)):
                if sparse:
                    file.seek(block_size, 1)
                file.write(b"a" * block_size)

    async def fill_image_vm(
        self,
        vm: QubesVM,
        volume: str,
        size: int | None = None,
        sparse: bool = False,
    ) -> None:
        """Fill a volume of vm with data, as fill_image does."""
        path = await vm.storage.export(volume)
        try:
            self.fill_image(path, size=size, sparse=sparse)
        finally:
            await vm.storage.export_end(volume, path)

    # NOTE: this was create_basic_vms
    async def create_backup_vms(
        self, pool: "Pool | None" = None
    ) -> list[QubesVM]:
        """Create the qubes to back up, with data in their images, and return
        them.

        They are a network qube, an AppVM using it, an HVM StandaloneVM, a
        template, an AppVM of that template and a disposable template.
        """
        template = self.app.default_template

        vms = []
        vmname = self.make_vm_name("test-net")
        self.log.debug("Creating %s", vmname)
        testnet = self.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name=vmname,
            template=template,
            provides_network=True,
            label="red",
        )
        await testnet.create_on_disk(pool=pool)
        testnet.features["service.ntpd"] = True
        vms.append(testnet)
        await self.fill_image_vm(testnet, "private", 20 * 1024 * 1024)

        vmname = self.make_vm_name("test1")
        self.log.debug("Creating %s", vmname)
        testvm1 = self.app.add_new_vm(
            qubes.vm.appvm.AppVM, name=vmname, template=template, label="red"
        )
        testvm1.netvm = testnet
        await testvm1.create_on_disk(pool=pool)
        vms.append(testvm1)
        await self.fill_image_vm(testvm1, "private", 100 * 1024 * 1024)

        vmname = self.make_vm_name("testhvm1")
        self.log.debug("Creating %s", vmname)
        testvm2 = self.app.add_new_vm(
            qubes.vm.standalonevm.StandaloneVM,
            name=vmname,
            virt_mode="hvm",
            label="red",
        )
        await testvm2.create_on_disk(pool=pool)
        await self.fill_image_vm(testvm2, "root", 1024 * 1024 * 1024, True)
        vms.append(testvm2)

        vmname = self.make_vm_name("template")
        self.log.debug("Creating %s", vmname)
        testvm3 = self.app.add_new_vm(
            qubes.vm.templatevm.TemplateVM, name=vmname, label="red"
        )
        await testvm3.create_on_disk(pool=pool)
        await self.fill_image_vm(testvm3, "root", 100 * 1024 * 1024, True)
        vms.append(testvm3)

        vmname = self.make_vm_name("custom")
        self.log.debug("Creating %s", vmname)
        testvm4 = self.app.add_new_vm(
            qubes.vm.appvm.AppVM, name=vmname, template=testvm3, label="red"
        )
        await testvm4.create_on_disk(pool=pool)
        vms.append(testvm4)

        vmname = self.make_vm_name("dvm")
        self.log.debug("Creating %s", vmname)
        testvm5 = self.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name=vmname,
            template=testvm3,
            label="red",
            template_for_dispvms=True,
        )
        await testvm5.create_on_disk(pool=pool)
        testvm5.features["qrexec"] = True
        testvm5.features["supported-rpc.qubes.WaitForRunningSystem"] = True
        testvm5.features["supported-rpc.qubes.WaitForSession"] = True
        testvm5.features["preload-dispvm-max"] = 0
        testvm5.features["preload-dispvm"] = ""
        vms.append(testvm5)

        self.app.save()

        return vms

    async def make_backup(
        self,
        vms: Iterable[QubesVM],
        target: str | None = None,
        expect_failure: bool = False,
        **kwargs: object,
    ) -> None:
        """Back up vms to target, the backup directory by default.

        Use the passphrase qubes unless one is given. Fail the test on an error,
        unless expect_failure is set, then raise it.
        """
        if target is None:
            target = self.backupdir
        try:
            backup = qubes.backup.Backup(
                self.app, vms, target_dir=target, **kwargs
            )
        except qubes.exc.QubesException as e:
            if not expect_failure:
                pytest.fail("QubesException during backup_prepare: %s" % str(e))
            raise

        if "passphrase" not in kwargs:
            backup.passphrase = "qubes"

        try:
            await backup.backup_do()
        except qubes.exc.QubesException as e:
            if not expect_failure:
                pytest.fail("QubesException during backup_do: %s" % str(e))
            raise

    async def remove_vms(self, vms: Iterable[QubesVM]) -> None:
        """Clear the network and disposable template of vms, then remove
        them.
        """
        vms = list(vms)
        for vm in vms:
            vm.netvm = None
            vm.default_dispvm = None
        await qubes.tests.remove_vms_async(vms, app=self.app)

    async def restore_backup(
        self,
        source: str | None = None,
        appvm: QubesVM | None = None,
        options: dict[str, object] | None = None,
        expect_errors: Sequence[str] | None = None,
        manipulate_restore_info: (
            Callable[[dict[str, object]], dict[str, object]] | None
        ) = None,
        passphrase: str = "qubes",
    ) -> None:
        """Restore the backup at source, or the newest one in the backup
        directory, through qubesadmin.

        Fail the test on logged restore errors that do not start with one of
        expect_errors. Then remove the backup file, unless it was read from a
        qube or is a directory.
        """
        # pylint: disable=import-outside-toplevel
        try:
            import qubesadmin
            import qubesadmin.backup.restore
            import qubesadmin.exc
        except ImportError:
            pytest.skip("qubesadmin module not available")

        if source is None:
            backupfile = os.path.join(
                self.backupdir, sorted(os.listdir(self.backupdir))[-1]
            )
        else:
            backupfile = source

        client_app = qubesadmin.Qubes()
        backup_vm = None
        if appvm:
            backup_vm = await asyncio.to_thread(
                client_app.domains.__getitem__, appvm.name
            )
        restore_op = await asyncio.to_thread(
            qubesadmin.backup.restore.BackupRestore,
            client_app,
            backupfile,
            backup_vm,  # type: ignore[arg-type]
            passphrase,
        )
        if options:
            for key, value in options.items():
                setattr(restore_op.options, key, value)
        restore_info = await asyncio.to_thread(restore_op.get_restore_info)
        if callable(manipulate_restore_info):
            restore_info = manipulate_restore_info(restore_info)
        self.log.debug(restore_op.get_restore_summary(restore_info))

        await asyncio.to_thread(restore_op.restore_do, restore_info)

        errors = []
        if expect_errors is None:
            expect_errors = []
        else:
            assert (
                not self.error_detected.empty()
            ), "Restore errors expected, but none detected"
        while not self.error_detected.empty():
            current_error = self.error_detected.get()
            if any(map(current_error.startswith, expect_errors)):
                continue
            errors.append(current_error)
        assert (
            len(errors) == 0
        ), "Error(s) detected during backup_restore_do: %s" % "\n".join(errors)
        if not backup_vm and not os.path.isdir(backupfile):
            os.unlink(backupfile)

    @staticmethod
    def create_sparse(path: str, size: int) -> None:
        """Create an empty sparse file of size bytes at path."""
        with open(path, "wb") as file:
            file.truncate(size)

    @staticmethod
    async def vm_checksum(
        vms: Iterable[QubesVM],
    ) -> dict[str, dict[str, str]]:
        """Return the SHA-1 of each saved writable volume of vms, by qube name
        and volume name.
        """
        hashes: dict[str, dict[str, str]] = {}
        for vm in vms:
            assert isinstance(vm, qubes.vm.qubesvm.QubesVM)
            hashes[vm.name] = {}
            for name, volume in vm.volumes.items():
                if not volume.rw or not volume.save_on_stop:
                    continue
                vol_path = await qubes.utils.coro_maybe(volume.export())
                hasher = hashlib.sha1()
                with open(vol_path, "rb") as afile:
                    for buf in iter(
                        functools.partial(afile.read, 4096000), b""
                    ):
                        hasher.update(buf)
                await qubes.utils.coro_maybe(volume.export_end(vol_path))
                hashes[vm.name][name] = hasher.hexdigest()
        return hashes

    @staticmethod
    def get_vms_info(
        vms: Iterable[QubesVM],
    ) -> dict[str, VMInfo]:
        """Get VM metadata, for comparing VM later without holding actual
        reference to the old object."""

        vms_info = {}
        for vm in vms:
            vm_info: VMInfo = {
                "properties": {},
                "default": {},
                "features": {},
                "devices": {},
            }
            for prop in (
                "name",
                "kernel",
                "memory",
                "maxmem",
                "kernelopts",
                "services",
                "vcpus",
                "include_in_backups",
                "default_user",
                "qrexec_timeout",
                "autostart",
                "pci_strictreset",
                "debug",
                "internal",
                "netvm",
                "template",
                "label",
            ):
                if not hasattr(vm, prop):
                    continue
                vm_info["properties"][prop] = str(getattr(vm, prop))
                vm_info["default"][prop] = vm.property_is_default(prop)
            vm_info["features"].update(vm.features)
            for dev_class in vm.devices.keys():
                vm_info["devices"][dev_class] = {}
                for ass in vm.devices[dev_class].get_assigned_devices():
                    vm_info["devices"][dev_class][str(ass)] = ass.options
            vms_info[vm.name] = vm_info

        return vms_info

    async def assert_correctly_restored(
        self,
        vms_info: dict[str, VMInfo],
        orig_hashes: dict[str, dict[str, str]],
    ) -> None:
        """Verify if restored VMs are identical to those before backup.

        :param vms_info: result of :py:meth:`get_vms_info` on original VMs
        :param orig_hashes: result of :py:meth:`vm_checksum` on original VMs,
            before backup
        :return:
        """
        for vm_name, vm_info in vms_info.items():
            assert vm_name in self.app.domains
            restored_vm = self.app.domains[vm_name]
            for prop in vm_info["properties"]:
                assert vm_info["default"][
                    prop
                ] == restored_vm.property_is_default(
                    prop
                ), "VM {} - property {} differs in being default".format(
                    vm_name, prop
                )
                if not vm_info["default"][prop]:
                    assert vm_info["properties"][prop] == str(
                        getattr(restored_vm, prop)
                    ), "VM {} - property {} not properly restored".format(
                        vm_name, prop
                    )
            for feature, value in vm_info["features"].items():
                if (
                    feature.startswith("preload-dispvm")
                    and feature != "preload-dispvm-max"
                ):
                    assert restored_vm.features.get(feature, None) is None
                    continue
                assert value == restored_vm.features.get(
                    feature
                ), "VM {} - feature {} not properly restored".format(
                    vm_name, feature
                )
            for dev_class, devices in vm_info["devices"].items():
                for dev, options in devices.items():
                    found = False
                    for restored_dev_ass in restored_vm.devices[
                        dev_class
                    ].get_assigned_devices():
                        if str(restored_dev_ass) == dev:
                            found = True
                            assert (
                                options == restored_dev_ass.options
                            ), "VM {} - {} device {} options mismatch".format(
                                vm_name, dev_class, str(dev)
                            )
                    assert found, "VM {} - {} device {} not restored".format(
                        vm_name, dev_class, dev
                    )

            if orig_hashes:
                hashes = (await self.vm_checksum([restored_vm]))[
                    restored_vm.name
                ]
                assert (
                    orig_hashes[vm_name] == hashes
                ), "VM {} - disk images are not properly restored".format(
                    vm_name
                )


class BackupVMEnv(BackupEnv):
    """A BackupEnv with a qube to back up to, backupvm"""

    def __init__(
        self,
        qubesd: PrivateQubesd,
        template: str | None = None,
    ) -> None:
        super().__init__(qubesd, template)
        self.backupvm: AppVM

    async def setup(self) -> None:
        """Do the BackupEnv setup and create backupvm from the template."""
        await super().setup()
        self.backupvm = self.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            label="red",
            name=self.make_vm_name("backupvm"),
            template=self.template,
        )
        await self.backupvm.create_on_disk()


_EnvT = TypeVar("_EnvT", bound=BackupEnv)


@contextlib.asynccontextmanager
async def backup_env_for(
    env_class: type[_EnvT],
    qubesd: PrivateQubesd,
    template: str | None = None,
) -> AsyncIterator[_EnvT]:
    """Set up an env_class, a BackupEnv, on the private qubesd, and tear it
    down after the test"""
    env = env_class(qubesd, template)
    try:
        await env.setup()
        env.setup_done = True
        yield env
    finally:
        try:
            await env.teardown()
        finally:
            env.__dict__.clear()


@pytest_asyncio.fixture(loop_scope="session")
async def backup_env(
    private_qubesd: PrivateQubesd,
) -> AsyncIterator[BackupEnv]:
    """Private qubesd: :py:class:`BackupEnv` with the default template"""
    async with backup_env_for(BackupEnv, private_qubesd) as env:
        yield env


@pytest_asyncio.fixture(loop_scope="session")
async def backupvm_env(
    private_qubesd: PrivateQubesd, template: str
) -> AsyncIterator[BackupVMEnv]:
    """Private qubesd: a BackupVMEnv for the template"""
    async with backup_env_for(BackupVMEnv, private_qubesd, template) as env:
        yield env


class TC_00_Backup:
    __test__ = True

    async def test_000_basic_backup(self, backup_env: BackupEnv) -> None:
        env = backup_env
        vms = await env.create_backup_vms()
        try:
            orig_hashes = await env.vm_checksum(vms)
            vms_info = env.get_vms_info(vms)
            await env.make_backup(vms)
            await env.remove_vms(reversed(vms))
        finally:
            del vms
        await env.restore_backup()
        await env.assert_correctly_restored(vms_info, orig_hashes)

    async def test_001_compressed_backup(self, backup_env: BackupEnv) -> None:
        env = backup_env
        vms = await env.create_backup_vms()
        try:
            orig_hashes = await env.vm_checksum(vms)
            vms_info = env.get_vms_info(vms)
            await env.make_backup(vms, compressed=True)
            await env.remove_vms(reversed(vms))
        finally:
            del vms
        await env.restore_backup()
        await env.assert_correctly_restored(vms_info, orig_hashes)

    async def test_004_sparse_multipart(self, backup_env: BackupEnv) -> None:
        env = backup_env
        vms = []
        try:
            vmname = env.make_vm_name("testhvm2")
            env.log.debug("Creating %s", vmname)

            hvmtemplate = env.app.add_new_vm(
                qubes.vm.templatevm.TemplateVM,
                name=vmname,
                virt_mode="hvm",
                label="red",
            )
            await hvmtemplate.create_on_disk()
            env.fill_image(
                os.path.join(hvmtemplate.dir_path, "00file"),
                195 * 1024 * 1024 - 4096 * 3,
            )
            await env.fill_image_vm(
                hvmtemplate, "private", 195 * 1024 * 1024 - 4096 * 3
            )
            await env.fill_image_vm(
                hvmtemplate, "root", 1024 * 1024 * 1024, sparse=True
            )
            vms.append(hvmtemplate)
            env.app.save()
            orig_hashes = await env.vm_checksum(vms)
            vms_info = env.get_vms_info(vms)

            await env.make_backup(vms)
            await env.remove_vms(reversed(vms))
            await env.restore_backup()
            await env.assert_correctly_restored(vms_info, orig_hashes)
            # TODO check vm.backup_timestamp
        finally:
            del vms

    async def test_005_compressed_custom(self, backup_env: BackupEnv) -> None:
        env = backup_env
        vms = await env.create_backup_vms()
        try:
            orig_hashes = await env.vm_checksum(vms)
            vms_info = env.get_vms_info(vms)
            await env.make_backup(vms, compression_filter="bzip2")
            await env.remove_vms(reversed(vms))
            await env.restore_backup()
            await env.assert_correctly_restored(vms_info, orig_hashes)
        finally:
            del vms

    async def test_010_selective_restore(self, backup_env: BackupEnv) -> None:
        # create backup with internal dependencies (template, netvm etc)
        # try restoring only AppVMs (but not templates, netvms) - should
        # handle according to options set
        env = backup_env
        exclude = [env.make_vm_name("test-net"), env.make_vm_name("template")]

        def exclude_some(restore_info):
            for name in exclude:
                restore_info.pop(name)
            return restore_info

        vms = await env.create_backup_vms()
        try:
            orig_hashes = await env.vm_checksum(vms)
            vms_info = env.get_vms_info(vms)
            await env.make_backup(vms, compression_filter="bzip2")
            await env.remove_vms(reversed(vms))
            await env.restore_backup(manipulate_restore_info=exclude_some)
            for vm_name, vm_info in vms_info.items():
                if vm_name == env.make_vm_name("test1"):
                    # netvm was set to 'test-inst-test-net' - excluded
                    vm_info["properties"]["netvm"] = str(env.app.default_netvm)
                    vm_info["default"]["netvm"] = True
                elif vm_name in [
                    env.make_vm_name("custom"),
                    env.make_vm_name("dvm"),
                ]:
                    # template was set to 'test-inst-template' - excluded
                    vm_info["properties"]["template"] = str(
                        env.app.default_template
                    )
            for excluded in exclude:
                vms_info.pop(excluded, None)
            await env.assert_correctly_restored(vms_info, orig_hashes)
        finally:
            del vms

    async def test_020_encrypted_backup_non_ascii(
        self, backup_env: BackupEnv
    ) -> None:
        env = backup_env
        vms = await env.create_backup_vms()
        try:
            orig_hashes = await env.vm_checksum(vms)
            vms_info = env.get_vms_info(vms)
            await env.make_backup(vms, passphrase="zażółć gęślą jaźń")
            await env.remove_vms(reversed(vms))
            await env.restore_backup(passphrase="zażółć gęślą jaźń")
            await env.assert_correctly_restored(vms_info, orig_hashes)
        finally:
            del vms

    async def test_100_backup_dom0_no_restore(
        self, backup_env: BackupEnv
    ) -> None:
        env = backup_env
        # do not write it into dom0 home itself...
        os.mkdir("/var/tmp/test-backup")
        env.backupdir = "/var/tmp/test-backup"
        await env.make_backup([env.app.domains[0]])
        # TODO: think of some safe way to test restore...

    async def test_101_backup_dom0_to_dom0_home(
        self, backup_env: BackupEnv
    ) -> None:
        env = backup_env
        # Assure backing up dom0 to dom0 home itself is refused...
        local_user = grp.getgrnam("qubes").gr_mem[0]
        home_dir = pwd.getpwnam(local_user).pw_dir
        with pytest.raises(qubes.exc.QubesException):
            await env.make_backup(
                [env.app.domains[0]],
                target_vm=env.app.domains[0],
                target=home_dir,
                expect_failure=True,
            )
        with pytest.raises(qubes.exc.QubesException):
            await env.make_backup(
                [env.app.domains[0]],
                target_vm=env.app.domains[0],
                target=os.path.join(home_dir, "somedir"),
                expect_failure=True,
            )

    async def test_200_restore_over_existing_directory(
        self, backup_env: BackupEnv
    ) -> None:
        """
        Regression test for #1386
        :return:
        """
        env = backup_env
        vms = await env.create_backup_vms()
        try:
            orig_hashes = await env.vm_checksum(vms)
            vms_info = env.get_vms_info(vms)
            await env.make_backup(vms)
            test_dir = vms[0].dir_path
            await env.remove_vms(reversed(vms))
            os.mkdir(test_dir)
            with open(
                os.path.join(test_dir, "some-file.txt"), "w", encoding="utf-8"
            ) as file:
                file.write("test file\n")
            await env.restore_backup()
            await env.assert_correctly_restored(vms_info, orig_hashes)
        finally:
            del vms

    async def test_210_auto_rename(self, backup_env: BackupEnv) -> None:
        """
        Test for #869
        :return:
        """
        env = backup_env
        vms = await env.create_backup_vms()
        vms_info = env.get_vms_info(vms)
        try:
            await env.make_backup(vms)
            await env.restore_backup(options={"rename_conflicting": True})
            for vm_name, vm_info in vms_info.items():
                restored_vm = env.app.domains[vm_name + "-1"]
                if (
                    vm_info["properties"]["netvm"]
                    and not vm_info["default"]["netvm"]
                ):
                    assert (
                        restored_vm.netvm.name
                        == vm_info["properties"]["netvm"] + "-1"
                    )
        finally:
            del vms

    @skip_unless_lvm_pool_exists
    async def test_300_backup_lvm(self, backup_env: BackupEnv) -> None:
        env = backup_env
        volume_group, thin_pool = (
            qubes.tests.storage_lvm.DEFAULT_LVM_POOL.split("/", 1)
        )
        env.pool = env.find_pool(volume_group, thin_pool)
        if not env.pool:
            env.pool = await env.app.add_pool(
                **qubes.tests.storage_lvm.POOL_CONF
            )
            env.created_pool = True
        vms = await env.create_backup_vms(pool=env.pool)
        try:
            orig_hashes = await env.vm_checksum(vms)
            vms_info = env.get_vms_info(vms)
            await env.make_backup(vms)
            await env.remove_vms(reversed(vms))
            await env.restore_backup()
            await env.assert_correctly_restored(vms_info, orig_hashes)
        finally:
            del vms

    @skip_unless_lvm_pool_exists
    async def test_301_restore_to_lvm(self, backup_env: BackupEnv) -> None:
        env = backup_env
        volume_group, thin_pool = (
            qubes.tests.storage_lvm.DEFAULT_LVM_POOL.split("/", 1)
        )
        env.pool = env.find_pool(volume_group, thin_pool)
        if not env.pool:
            env.pool = await env.app.add_pool(
                **qubes.tests.storage_lvm.POOL_CONF
            )
            env.created_pool = True
        vms = await env.create_backup_vms()
        try:
            orig_hashes = await env.vm_checksum(vms)
            vms_info = env.get_vms_info(vms)
            await env.make_backup(vms)
            await env.remove_vms(reversed(vms))
            await env.restore_backup(options={"override_pool": env.pool.name})
            await env.assert_correctly_restored(vms_info, orig_hashes)
            for vm_name in vms_info:
                vm = env.app.domains[vm_name]
                for volume in vm.volumes.values():
                    if volume.save_on_stop:
                        assert volume.pool == env.pool.name
        finally:
            del vms


class TC_10_BackupVM:
    """Tests that send the backup to a qube and restore it from there."""

    __test__ = True

    async def test_100_send_to_vm_file_with_spaces(
        self, backupvm_env: BackupVMEnv
    ) -> None:
        """Check that a backup saved in a qube directory with spaces in its name
        restores the qubes.
        """
        env = backupvm_env
        vms = await env.create_backup_vms()
        orig_hashes = await env.vm_checksum(vms)
        vms_info = env.get_vms_info(vms)
        try:
            await env.backupvm.start()
            await env.backupvm.run_for_stdio(
                "mkdir '/var/tmp/backup directory'"
            )
            await env.make_backup(
                vms,
                target_vm=env.backupvm,
                compressed=True,
                target="/var/tmp/backup directory",
            )
            await env.remove_vms(reversed(vms))
            backup_path, _ = await env.backupvm.run_for_stdio(
                "ls /var/tmp/backup*/qubes-backup*"
            )
            backup_path = backup_path.decode().strip()
            await env.restore_backup(source=backup_path, appvm=env.backupvm)
            await env.assert_correctly_restored(vms_info, orig_hashes)
        finally:
            del vms

    async def test_110_send_to_vm_command(
        self, backupvm_env: BackupVMEnv
    ) -> None:
        """Check that a backup piped to a command in a qube restores the qubes
        when read back with a command.
        """
        env = backupvm_env
        vms = await env.create_backup_vms()
        orig_hashes = await env.vm_checksum(vms)
        vms_info = env.get_vms_info(vms)
        try:
            await env.backupvm.start()
            await env.make_backup(
                vms,
                target_vm=env.backupvm,
                compressed=True,
                target="dd of=/var/tmp/backup-test",
            )
            await env.remove_vms(reversed(vms))
            await env.restore_backup(
                source="dd if=/var/tmp/backup-test", appvm=env.backupvm
            )
            await env.assert_correctly_restored(vms_info, orig_hashes)
        finally:
            del vms

    async def test_110_send_to_vm_no_space(
        self, backupvm_env: BackupVMEnv
    ) -> None:
        """
        Check whether backup properly report failure when no enough space is
        available
        :return:
        """
        env = backupvm_env
        vms = await env.create_backup_vms()
        try:
            await env.backupvm.start()
            await env.backupvm.run_for_stdio(
                # add sbin in Debian/Whonix for mkfs.ext4
                "PATH=$PATH:/usr/sbin;"
                # Debian 7 has too old losetup to handle loop-control device
                "mknod /dev/loop0 b 7 0;"
                "truncate -s 50M /home/user/backup.img && "
                "mkfs.ext4 -F /home/user/backup.img && "
                "mkdir /home/user/backup && "
                "mount /home/user/backup.img /home/user/backup -o loop &&"
                "chmod 777 /home/user/backup",
                user="root",
            )
            with pytest.raises(qubes.exc.QubesException):
                await env.make_backup(
                    vms,
                    target_vm=env.backupvm,
                    compressed=False,
                    target="/home/user/backup",
                    expect_failure=True,
                )
        finally:
            del vms
