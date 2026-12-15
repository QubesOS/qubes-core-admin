#
# The Qubes OS Project, http://www.qubes-os.org
#
# Copyright (C) 2016 Marek Marczykowski-Górecki
#                               <marmarek@invisiblethingslab.com>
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

"""Storage pool integration tests. They add pools and use volume objects, so
they run a private qubesd with the private_qubesd fixture."""

import asyncio
import contextlib
import os
import shutil
import subprocess
from collections.abc import AsyncIterator, Callable
from contextlib import suppress
from typing import TypeVarTuple, Unpack

import pytest
import pytest_asyncio

import qubes.exc
import qubes.storage.lvm
import qubes.tests
import qubes.tests.storage_lvm
import qubes.tests.storage_reflink
import qubes.tests.storage_zfs
import qubes.utils
import qubes.vm.appvm
import qubes.vm.standalonevm
from qubes.storage import Pool
from qubes.storage.lvm import ThinPool
from qubes.tests.plugin import PrivateQubesd
from qubes.vm.appvm import AppVM
from qubes.vm.qubesvm import QubesVM
from qubes.vm.standalonevm import StandaloneVM

# pylint: disable=redefined-outer-name

_Ts = TypeVarTuple("_Ts")


def _skip_mark(
    unittest_skip: Callable[[Callable[[], None]], object],
) -> pytest.MarkDecorator:
    """Turn a unittest skip decorator into a pytest mark"""
    probe = unittest_skip(lambda: None)
    return pytest.mark.skipif(
        getattr(probe, "__unittest_skip__", False),
        reason=getattr(probe, "__unittest_skip_why__", ""),
    )


class StorageEnv:
    """What the tests work on, in a private qubesd: two AppVMs, a StandaloneVM
    and the pool under test"""

    # set by the init_pool() of some pools
    dir_path: str
    created_pool: bool
    pool_backing_file: str
    pool_test_dataset: str

    def __init__(self, qubesd: PrivateQubesd) -> None:
        self.qubesd = qubesd
        self.app = qubesd.app
        self.log = qubesd.log
        self.old_default_pool: Pool | None = None
        self.vm1: AppVM | None = None
        self.vm2: AppVM | None = None
        self.standalone_vm1: StandaloneVM | None = None
        self.pool: Pool | None = None
        self._cleanups = contextlib.ExitStack()

    def add_cleanup(
        self,
        func: Callable[[Unpack[_Ts]], object],
        *args: Unpack[_Ts],
    ) -> None:
        """Call func with args after the test. The last added runs first."""
        self._cleanups.callback(func, *args)

    async def wait_for_session(self, vm: QubesVM) -> None:
        """Wait until the GUI session of the running vm is up."""
        await qubes.tests.wait_for_session(vm, self.log)

    async def start_vm(self, vm: QubesVM) -> None:
        """Start a VM and wait for it to be fully up"""
        await vm.start()
        await self.wait_for_session(vm)

    async def setup(self, pool_test: "StorageTestMixin") -> None:
        """Create the test qubes and the pool of pool_test, and save the app."""
        self.qubesd.init_default_template()
        self.old_default_pool = self.app.default_pool
        self.vm1 = self.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name=self.qubesd.make_vm_name("vm1"),
            label="red",
        )
        await self.vm1.create_on_disk()
        self.vm2 = self.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name=self.qubesd.make_vm_name("vm2"),
            label="red",
        )
        await self.vm2.create_on_disk()
        self.standalone_vm1 = self.app.add_new_vm(
            qubes.vm.standalonevm.StandaloneVM,
            name=self.qubesd.make_vm_name("standalone-vm1"),
            label="red",
        )
        self.standalone_vm1.clone_properties(self.app.default_template)
        self.standalone_vm1.features.update(self.app.default_template.features)
        await self.standalone_vm1.clone_disk_files(self.app.default_template)
        self.pool = None
        await pool_test.init_pool(self)
        self.app.save()

    async def teardown(self, pool_test: "StorageTestMixin") -> None:
        """Kill and remove the test qubes, restore the default pool and remove
        the pool of pool_test.
        """
        try:
            for vm in (self.vm1, self.vm2):
                if vm is not None:
                    with suppress(qubes.exc.QubesException):
                        await vm.kill()
            for vm in (self.vm1, self.vm2):
                if vm is not None:
                    del self.app.domains[vm]
            self.vm1 = self.vm2 = self.standalone_vm1 = None
            if self.old_default_pool is not None:
                self.app.default_pool = self.old_default_pool
            if self.pool is not None:
                await pool_test.cleanup_pool(self)
            self.pool = None
        finally:
            self._cleanups.close()


@pytest_asyncio.fixture(loop_scope="session")
async def storage_env(
    private_qubesd: PrivateQubesd,
    request: pytest.FixtureRequest,
) -> AsyncIterator[StorageEnv]:
    """A :py:class:`StorageEnv` with the pool of the test class"""
    env = StorageEnv(private_qubesd)
    try:
        await env.setup(request.instance)
        yield env
    finally:
        await env.teardown(request.instance)


class StorageTestMixin:
    async def init_pool(self, env: StorageEnv) -> None:
        """Initialize storage pool to be tested, store it in env.pool"""
        raise NotImplementedError

    async def cleanup_pool(self, env: StorageEnv) -> None:
        """Remove tested storage pool"""
        raise NotImplementedError

    async def test_000_volatile(self, storage_env: StorageEnv) -> None:
        """Test if volatile volume is really volatile"""
        env = storage_env
        assert env.pool is not None and env.vm1 is not None
        size = 32 * 1024 * 1024
        volume_config = {
            "pool": env.pool.name,
            "size": size,
            "save_on_stop": False,
            "rw": True,
        }
        testvol = env.vm1.storage.init_volume("testvol", volume_config)
        await qubes.utils.coro_maybe(testvol.create())
        del testvol
        env.app.save()
        await env.vm1.start()
        await env.wait_for_session(env.vm1)

        # volatile image not clean
        await env.vm1.run_for_stdio(
            "cmp -n 16K /dev/xvdf /dev/zero", user="root"
        )
        # volatile image not volatile; check two markers: at the very beginning,
        # and at a later offset
        await env.vm1.run_for_stdio("echo test123 > /dev/xvdf", user="root")
        await env.vm1.run_for_stdio(
            "echo test123 | dd of=/dev/xvdf seek=1M bs=1", user="root"
        )
        await env.vm1.shutdown(wait=True)
        await env.vm1.start()
        await env.vm1.run_for_stdio(
            "cmp -n 16K /dev/xvdf /dev/zero", user="root"
        )
        await env.vm1.run_for_stdio(
            "! dd if=/dev/xvdf bs=1 skip=1M count=7 | grep test123", user="root"
        )

    async def test_001_non_volatile(self, storage_env: StorageEnv) -> None:
        """Test if non-volatile volume is really non-volatile"""
        env = storage_env
        assert env.pool is not None and env.vm1 is not None
        size = 32 * 1024 * 1024
        volume_config = {
            "pool": env.pool.name,
            "size": size,
            "save_on_stop": True,
            "rw": True,
        }
        testvol = env.vm1.storage.init_volume("testvol", volume_config)
        await qubes.utils.coro_maybe(testvol.create())
        del testvol
        env.app.save()
        await env.vm1.start()
        await env.wait_for_session(env.vm1)
        # non-volatile image not clean
        await env.vm1.run_for_stdio(
            "head -c {} /dev/zero 2>&1 | diff -q /dev/xvdf - 2>&1".format(size),
            user="root",
        )

        await env.vm1.run_for_stdio("echo test123 > /dev/xvdf", user="root")
        await env.vm1.shutdown(wait=True)
        await env.vm1.start()
        # non-volatile image volatile
        with pytest.raises(subprocess.CalledProcessError):
            await env.vm1.run_for_stdio(
                "head -c {} /dev/zero 2>&1 | diff -q /dev/xvdf - 2>&1".format(
                    size
                ),
                user="root",
            )

    async def test_002_read_only(self, storage_env: StorageEnv) -> None:
        """Test read-only volume"""
        env = storage_env
        assert env.pool is not None and env.vm1 is not None
        size = 32 * 1024 * 1024
        volume_config = {
            "pool": env.pool.name,
            "size": size,
            "save_on_stop": False,
            "rw": False,
        }
        testvol = env.vm1.storage.init_volume("testvol", volume_config)
        await qubes.utils.coro_maybe(testvol.create())
        del testvol
        env.app.save()
        await env.vm1.start()
        # non-volatile image not clean
        await env.vm1.run_for_stdio(
            "head -c {} /dev/zero 2>&1 | diff -q /dev/xvdf - 2>&1".format(size),
            user="root",
        )
        # Write to read-only volume unexpectedly succeeded
        with pytest.raises(subprocess.CalledProcessError):
            await env.vm1.run_for_stdio("echo test123 > /dev/xvdf", user="root")
        # read-only volume modified
        await env.vm1.run_for_stdio(
            "head -c {} /dev/zero 2>&1 | diff -q /dev/xvdf - 2>&1".format(size),
            user="root",
        )

    async def test_003_snapshot(self, storage_env: StorageEnv) -> None:
        """Test snapshot volume data propagation"""
        env = storage_env
        assert (
            env.pool is not None and env.vm1 is not None and env.vm2 is not None
        )
        size = 128 * 1024 * 1024
        volume_config = {
            "pool": env.pool.name,
            "size": size,
            "save_on_stop": True,
            "rw": True,
        }
        testvol = env.vm1.storage.init_volume("testvol", volume_config)
        await qubes.utils.coro_maybe(testvol.create())
        volume_config = {
            "pool": env.pool.name,
            "size": size,
            "snap_on_start": True,
            "source": testvol.vid,
            "rw": True,
        }
        del testvol
        testvol_snap = env.vm2.storage.init_volume("testvol", volume_config)
        await qubes.utils.coro_maybe(testvol_snap.create())
        del testvol_snap
        env.app.save()
        await env.vm1.start()
        await env.vm2.start()
        await asyncio.wait(
            [
                asyncio.create_task(env.wait_for_session(env.vm1)),
                asyncio.create_task(env.wait_for_session(env.vm2)),
            ]
        )

        try:
            await env.vm1.run_for_stdio(
                "head -c {} /dev/zero 2>&1 | diff -q /dev/xvdf - 2>&1".format(
                    size
                ),
                user="root",
            )
        except subprocess.CalledProcessError:
            pytest.fail("origin image not clean")

        try:
            await env.vm2.run_for_stdio(
                "head -c {} /dev/zero | diff -q /dev/xvdf -".format(size),
                user="root",
            )
        except subprocess.CalledProcessError:
            pytest.fail("snapshot image not clean")

        try:
            await env.vm1.run_for_stdio(
                "echo test123 > /dev/xvdf && sync", user="root"
            )
        except subprocess.CalledProcessError:
            pytest.fail("Write to read-write volume failed")
        try:
            await env.vm2.run_for_stdio(
                "head -c {} /dev/zero 2>&1 | diff -q /dev/xvdf - 2>&1".format(
                    size
                ),
                user="root",
            )
        except subprocess.CalledProcessError:
            pytest.fail("origin changes propagated to snapshot too early")
        await env.vm1.shutdown(wait=True)

        # after origin shutdown there should be still no change

        try:
            await env.vm2.run_for_stdio(
                "head -c {} /dev/zero 2>&1 | diff -q /dev/xvdf - 2>&1".format(
                    size
                ),
                user="root",
            )
        except subprocess.CalledProcessError:
            pytest.fail("origin changes propagated to snapshot too early2")

        await env.vm2.shutdown(wait=True)
        await env.start_vm(env.vm2)

        # only after target VM restart changes should be visible

        try:
            await env.vm2.run_for_stdio(
                "head -c {} /dev/zero 2>&1 | diff -q /dev/xvdf - 2>&1".format(
                    size
                ),
                user="root",
            )
        except subprocess.CalledProcessError:
            pass
        else:
            pytest.fail("origin changes not visible in snapshot")

        await env.vm2.shutdown(wait=True)

        # change origin again ...

        await env.start_vm(env.vm1)
        try:
            await env.vm1.run_for_stdio(
                "echo test456 > /dev/xvdf && sync", user="root"
            )
        except subprocess.CalledProcessError:
            pytest.fail("Write to read-write volume failed2")
        await env.vm1.shutdown(wait=True)

        # ... and check that the snapshot is not stuck

        await env.start_vm(env.vm2)
        try:
            await env.vm2.run_for_stdio(
                "echo test456 | cat - /dev/zero |"
                " head -c {} | diff -q /dev/xvdf - 2>&1".format(size),
                user="root",
            )
        except subprocess.CalledProcessError:
            pytest.fail("origin changes did not refresh snapshot")

    async def test_004_snapshot_non_persistent(
        self, storage_env: StorageEnv
    ) -> None:
        """Test snapshot volume non-persistence"""
        env = storage_env
        assert (
            env.pool is not None and env.vm1 is not None and env.vm2 is not None
        )
        size = 128 * 1024 * 1024
        volume_config = {
            "pool": env.pool.name,
            "size": size,
            "save_on_stop": True,
            "rw": True,
        }
        testvol = env.vm1.storage.init_volume("testvol", volume_config)
        await qubes.utils.coro_maybe(testvol.create())
        volume_config = {
            "pool": env.pool.name,
            "size": size,
            "snap_on_start": True,
            "source": testvol.vid,
            "rw": True,
        }
        del testvol
        testvol_snap = env.vm2.storage.init_volume("testvol", volume_config)
        await qubes.utils.coro_maybe(testvol_snap.create())
        del testvol_snap
        env.app.save()
        await env.vm2.start()
        await env.wait_for_session(env.vm2)

        # snapshot image not clean
        await env.vm2.run_for_stdio(
            "head -c {} /dev/zero | diff -q /dev/xvdf -".format(size),
            user="root",
        )

        # Write to read-write snapshot volume failed
        await env.vm2.run_for_stdio(
            "echo test123 > /dev/xvdf && sync", user="root"
        )
        await env.vm2.shutdown(wait=True)
        await env.vm2.start()

        # changes on snapshot survived VM restart
        await env.vm2.run_for_stdio(
            "head -c {} /dev/zero 2>&1 | diff -q /dev/xvdf - 2>&1".format(size),
            user="root",
        )

    async def test_005_size_after_clone(self, storage_env: StorageEnv) -> None:
        """Test snapshot volume non-persistence"""
        env = storage_env
        assert (
            env.pool is not None and env.vm1 is not None and env.vm2 is not None
        )
        size = 128 * 1024 * 1024
        volume_config = {
            "pool": env.pool.name,
            "size": size,
            "save_on_stop": True,
            "rw": True,
        }
        testvol = env.vm1.storage.init_volume("testvol", volume_config)
        await qubes.utils.coro_maybe(testvol.create())
        assert testvol.size == size
        volume_config = {
            "pool": env.pool.name,
            "size": size // 2,
            "save_on_stop": True,
            "rw": True,
        }
        testvol2 = env.vm2.storage.init_volume("testvol2", volume_config)
        await qubes.utils.coro_maybe(testvol2.create())
        assert testvol2.size == size // 2
        await qubes.utils.coro_maybe(testvol2.import_volume(testvol))
        assert testvol2.size == size

    async def test_006_no_revisions(self, storage_env: StorageEnv) -> None:
        """Test if no-revisions volume persists data, and blocks parallel
        access"""
        env = storage_env
        assert (
            env.pool is not None and env.vm1 is not None and env.vm2 is not None
        )
        env.vm1.storage.set_revisions_to_keep("private", -1)
        dir_path = "/var/tmp/test-pool2"
        pool2 = await env.app.add_pool(
            dir_path=dir_path, name="test-pool2", driver="file"
        )
        env.add_cleanup(shutil.rmtree, dir_path)

        size = 32 * 1024 * 1024
        volume_config = {
            "pool": env.pool.name,
            "size": size,
            "save_on_stop": True,
            "rw": True,
            "revisions_to_keep": -1,
        }
        testvol = env.vm1.storage.init_volume("testvol", volume_config)
        await qubes.utils.coro_maybe(testvol.create())
        volume2_config = {
            "pool": env.pool.name,
            "size": size,
            "snap_on_start": True,
            "source": testvol.vid,
            "rw": True,
        }
        testvol2 = env.vm2.storage.init_volume("testvol2", volume2_config)
        await qubes.utils.coro_maybe(testvol2.create())
        del testvol
        del testvol2

        volume3_config = {
            "pool": pool2.name,
            "size": size,
            "save_on_stop": True,
            "rw": True,
        }
        testvol3 = env.vm2.storage.init_volume("testvol3", volume3_config)
        await qubes.utils.coro_maybe(testvol3.create())

        env.app.save()
        await env.vm1.start()
        await env.wait_for_session(env.vm1)
        # non-volatile image not clean
        await env.vm1.run_for_stdio(
            "head -c {} /dev/zero 2>&1 | diff -q /dev/xvdf - 2>&1".format(size),
            user="root",
        )

        await env.vm1.run_for_stdio("echo test123 > /dev/xvdf", user="root")
        await env.vm1.shutdown(wait=True)
        await env.vm1.start()
        # non-volatile image volatile
        with pytest.raises(subprocess.CalledProcessError):
            await env.vm1.run_for_stdio(
                "head -c {} /dev/zero 2>&1 | diff -q /dev/xvdf - 2>&1".format(
                    size
                ),
                user="root",
            )

        # should not work
        with pytest.raises(qubes.exc.QubesException):
            await env.vm2.start()
        # clone within the same pool
        with pytest.raises(qubes.exc.QubesException):
            await env.vm2.storage.import_volume(
                env.vm2.storage.get_volume("private"),
                env.vm1.storage.get_volume("private"),
            )
        # clone to a different pool
        with pytest.raises(qubes.exc.QubesException):
            await env.vm2.storage.import_volume(
                env.vm2.storage.get_volume("testvol3"),
                env.vm1.storage.get_volume("testvol"),
            )
        # export is not blocked explicitly now, but its uses are (cross-pool
        # clone, backup)
        # with pytest.raises(qubes.exc.QubesException):
        #    path = await env.vm1.storage.export("testvol")
        #    # just in case it was allowed...
        #    await env.vm1.storage.export_end("testvol", path)

        # now shutdown vm1 and the above operations should work
        await env.vm1.shutdown(wait=True)
        await env.vm2.storage.import_volume(
            env.vm2.storage.get_volume("private"),
            env.vm1.storage.get_volume("private"),
        )
        await env.vm2.storage.import_volume(
            env.vm2.storage.get_volume("testvol3"),
            env.vm1.storage.get_volume("testvol"),
        )
        path = await env.vm1.storage.export("testvol")
        await env.vm1.storage.export_end("testvol", path)

        await env.vm2.start()
        stdout, _ = await env.vm2.run_for_stdio(
            "head -c 7 /dev/xvdf", user="root"
        )
        assert stdout == b"test123"

    async def test_007_standalone_clone_boot_mode_transition(
        self, storage_env: StorageEnv
    ) -> None:
        env = storage_env
        assert env.standalone_vm1 is not None
        env.standalone_vm1.features["boot-mode.kernelopts.orig-mode"] = "test1"
        env.standalone_vm1.features["boot-mode.kernelopts.new-mode"] = "test2"
        env.standalone_vm1.features["boot-mode.active"] = "orig-mode"
        env.standalone_vm1.features["boot-mode.standalone-default"] = "new-mode"
        template_rootvol = env.app.default_template.storage.get_volume("root")
        standalone_vm1_rootvol = env.standalone_vm1.storage.get_volume("root")
        await qubes.utils.coro_maybe(
            env.standalone_vm1.storage.import_volume(
                standalone_vm1_rootvol, template_rootvol
            )
        )
        assert env.standalone_vm1.features["boot-mode.active"] == "new-mode"


class StorageFile(StorageTestMixin):
    __test__ = True

    async def init_pool(self, env: StorageEnv) -> None:
        assert env.vm1 is not None and env.vm2 is not None
        env.dir_path = "/var/tmp/test-pool"
        env.pool = await env.app.add_pool(
            dir_path=env.dir_path, name="test-pool", driver="file"
        )
        os.makedirs(
            os.path.join(env.dir_path, "appvms", env.vm1.name), exist_ok=True
        )
        os.makedirs(
            os.path.join(env.dir_path, "appvms", env.vm2.name), exist_ok=True
        )

    async def cleanup_pool(self, env: StorageEnv) -> None:
        await env.app.remove_pool("test-pool")
        shutil.rmtree(env.dir_path)


class StorageReflinkMixin(StorageTestMixin):
    fs_type: str | None = None
    pool_kwargs: dict[str, object] = {}

    async def cleanup_pool(self, env: StorageEnv) -> None:
        assert env.pool is not None
        await env.app.remove_pool(env.pool.name)

    async def init_pool(self, env: StorageEnv) -> None:
        assert self.fs_type is not None
        name = "test-reflink-integration-on-" + self.fs_type
        dir_path = os.path.join("/var/tmp", name)
        qubes.tests.storage_reflink.mkdir_fs(
            dir_path, self.fs_type, cleanup_via=env.add_cleanup
        )
        env.pool = await env.app.add_pool(
            name=name,
            dir_path=dir_path,
            driver="file-reflink",
            **self.pool_kwargs,
        )


class StorageReflinkOnBtrfs(StorageReflinkMixin):
    __test__ = True
    fs_type = "btrfs"


class StorageReflinkOnExt4(StorageReflinkMixin):
    __test__ = True
    fs_type = "ext4"
    pool_kwargs = {"setup_check": False}


@_skip_mark(qubes.tests.storage_lvm.skipUnlessLvmPoolExists)
class StorageLVM(StorageTestMixin):
    __test__ = True

    async def init_pool(self, env: StorageEnv) -> None:
        env.created_pool = False
        # check if the default LVM Thin pool qubes_dom0/pool00 exists
        volume_group, thin_pool = (
            qubes.tests.storage_lvm.DEFAULT_LVM_POOL.split("/", 1)
        )
        env.pool = self._find_pool(env, volume_group, thin_pool)
        if not env.pool:
            env.pool = await env.app.add_pool(
                **qubes.tests.storage_lvm.POOL_CONF
            )
            env.created_pool = True

    async def cleanup_pool(self, env: StorageEnv) -> None:
        """Remove the default lvm pool if it was created only for this test"""
        if env.created_pool:
            assert env.pool is not None
            await env.app.remove_pool(env.pool.name)

    @staticmethod
    def _find_pool(
        env: StorageEnv, volume_group: str, thin_pool: str
    ) -> ThinPool | None:
        """Returns the pool matching the specified ``volume_group`` &
        ``thin_pool``, or None.
        """
        pools = [
            p
            for p in env.app.pools
            if issubclass(p.__class__, qubes.storage.lvm.ThinPool)
        ]
        for pool in pools:
            if (
                pool.volume_group == volume_group
                and pool.thin_pool == thin_pool
            ):
                return pool
        return None


class StorageZFSMixin(StorageTestMixin):
    async def init_pool(self, env: StorageEnv, **kwargs: object) -> None:
        name = "test-reflink-integration-on-zfs"
        setup = qubes.tests.storage_zfs.setup_test_zfs_pool
        env.pool_backing_file, env.pool_test_dataset = setup(name)
        # also if adding the pool fails
        env.add_cleanup(
            qubes.tests.storage_zfs.teardown_test_zfs_pool,
            env.pool_backing_file,
            name,
        )
        env.pool = await env.app.add_pool(
            name=name,
            container=env.pool_test_dataset,
            driver="zfs",
            **kwargs,
        )

    async def cleanup_pool(self, env: StorageEnv) -> None:
        assert env.pool is not None
        await env.app.remove_pool(env.pool.name)


@_skip_mark(qubes.tests.storage_zfs.skip_unless_zfs_available)
class StorageZFS(StorageZFSMixin):
    __test__ = True
