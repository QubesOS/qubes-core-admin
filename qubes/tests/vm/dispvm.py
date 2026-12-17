# -*- encoding: utf-8 -*-
#
# The Qubes OS Project, http://www.qubes-os.org
#
# Copyright (C) 2017 Marek Marczykowski-Górecki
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

import unittest
from unittest import mock

import asyncio

import qubes.events
import qubes.vm.dispvm
import qubes.vm.appvm
import qubes.vm.templatevm
import qubes.tests
import qubes.tests.vm
import qubes.tests.vm.appvm


class TestApp(qubes.tests.vm.TestApp):
    def __init__(self):
        super().__init__()
        self.qid_counter = 0

    def add_new_vm(self, cls, **kwargs):
        qid = self.qid_counter
        if self.qid_counter == 0:
            self.qid_counter += 1
            vm = cls(self, None, **kwargs)
        else:
            self.qid_counter += 1
            vm = cls(self, None, qid=qid, **kwargs)
        self.domains[vm.name] = vm
        self.domains[vm] = vm
        return vm


class TC_00_DispVM(qubes.tests.QubesTestCase):
    def setUp(self):
        super().setUp()
        self.app = TestApp()
        self.app.save = mock.Mock()
        self.app.pools["default"] = qubes.tests.vm.appvm.TestPool(
            name="default"
        )
        self.app.pools["linux-kernel"] = qubes.tests.vm.appvm.TestPool(
            name="linux-kernel"
        )
        self.app.vmm.offline_mode = True
        self.app.default_dispvm = None
        self.adminvm = self.app.add_new_vm(qubes.vm.adminvm.AdminVM)
        self.template = self.app.add_new_vm(
            qubes.vm.templatevm.TemplateVM, name="test-template", label="red"
        )
        self.template.features["qrexec"] = True
        self.appvm = self.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name="test-vm",
            template=self.template,
            label="red",
        )
        self.appvm_alt = self.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name="test-vm-alt",
            template=self.template,
            label="red",
        )
        self.addCleanup(self.cleanup_dispvm)
        self.emitter = qubes.tests.TestEmitter()

    def tearDown(self):
        del self.emitter
        super().tearDown()

    def cleanup_dispvm(self):
        if hasattr(self, "dispvm"):
            self.dispvm.close()
            del self.dispvm
        self.template.close()
        self.appvm.close()
        self.appvm_alt.close()
        del self.appvm
        del self.appvm_alt
        del self.template
        del self.adminvm
        self.app.close()
        self.app.domains.clear()
        self.app.pools.clear()
        del self.app

    async def mock_coro(self, *args, **kwargs):
        pass

    def _test_event_handler(
        self, vm, event, *args, **kwargs
    ):  # pylint: disable=unused-argument
        if not hasattr(self, "event_handler"):
            # pylint: disable=attribute-defined-outside-init
            self.event_handler = {}
        self.event_handler.setdefault(vm.name, {})[event] = True

    def _test_event_was_handled(self, vm, event):
        if not hasattr(self, "event_handler"):
            # pylint: disable=attribute-defined-outside-init
            self.event_handler = {}
        return self.event_handler.get(vm, {}).get(event)

    @mock.patch("os.symlink")
    @mock.patch("os.makedirs")
    @mock.patch("qubes.storage.Storage")
    def test_000_from_appvm(self, mock_storage, mock_makedirs, mock_symlink):
        mock_storage.return_value.create.side_effect = self.mock_coro
        self.appvm.template_for_dispvms = True
        orig_getitem = self.app.domains.__getitem__
        with mock.patch.object(
            self.app, "domains", wraps=self.app.domains
        ) as mock_domains:
            mock_domains.configure_mock(
                **{
                    "get_new_unused_dispid": mock.Mock(return_value=42),
                    "__getitem__.side_effect": orig_getitem,
                }
            )
            dispvm = self.loop.run_until_complete(
                qubes.vm.dispvm.DispVM.from_appvm(self.appvm)
            )
            mock_domains.get_new_unused_dispid.assert_called_once_with()
        self.assertEqual(dispvm.name, "disp42")
        self.assertEqual(dispvm.template, self.appvm)
        self.assertEqual(dispvm.label, self.appvm.label)
        self.assertEqual(dispvm.auto_cleanup, True)
        mock_makedirs.assert_called_once_with(
            "/var/lib/qubes/appvms/" + dispvm.name, mode=0o775, exist_ok=True
        )
        mock_symlink.assert_not_called()

    @mock.patch("qubes.storage.Storage")
    def test_001_from_appvm_preload_reject_max(self, mock_storage):
        mock_storage.return_value.create.side_effect = self.mock_coro
        self.appvm.template_for_dispvms = True
        orig_getitem = self.app.domains.__getitem__
        self.appvm.features["supported-rpc.qubes.WaitForRunningSystem"] = True
        self.appvm.features["preload-dispvm-max"] = "0"
        with mock.patch.object(
            self.app, "domains", wraps=self.app.domains
        ) as mock_domains:
            mock_domains.configure_mock(
                **{
                    "get_new_unused_dispid": mock.Mock(return_value=42),
                    "__getitem__.side_effect": orig_getitem,
                }
            )
            self.loop.run_until_complete(
                qubes.vm.dispvm.DispVM.from_appvm(self.appvm, preload=True)
            )
            mock_domains.get_new_unused_dispid.assert_not_called()

    @mock.patch("qubes.vm.qubesvm.QubesVM.start")
    @mock.patch("os.symlink")
    @mock.patch("os.makedirs")
    @mock.patch("qubes.storage.Storage")
    def test_002_from_appvm_preload_use(
        self,
        mock_storage,
        mock_makedirs,
        mock_symlink,
        mock_start,
    ):
        # pylint: disable=unused-argument
        mock_storage.return_value.create.side_effect = self.mock_coro
        mock_start.side_effect = self.mock_coro
        self.appvm.template_for_dispvms = True

        self.appvm.features["supported-rpc.qubes.WaitForRunningSystem"] = True
        self.appvm.features["preload-dispvm-max"] = "1"
        orig_getitem = self.app.domains.__getitem__
        with mock.patch.object(
            self.app, "domains", wraps=self.app.domains
        ) as mock_domains:
            mock_qube = mock.Mock()
            mock_qube.template = self.appvm
            mock_qube.qrexec_timeout = self.appvm.qrexec_timeout
            mock_qube.preload_complete = mock.Mock(spec=asyncio.Event)
            mock_qube.preload_complete.is_set.return_value = True
            mock_qube.preload_complete.set = self.mock_coro
            mock_qube.preload_complete.clear = self.mock_coro
            mock_qube.preload_complete.wait = self.mock_coro
            mock_domains.configure_mock(
                **{
                    "get_new_unused_dispid": mock.Mock(return_value=42),
                    "__contains__.return_value": True,
                    "__getitem__.side_effect": lambda key: (
                        mock_qube if key == "disp42" else orig_getitem(key)
                    ),
                }
            )
            dispvm = self.loop.run_until_complete(
                qubes.vm.dispvm.DispVM.from_appvm(self.appvm, preload=True)
            )
            self.assertEqual(self.appvm.get_feat_preload(), ["disp42"])
            self.assertTrue(dispvm.is_preload)
            self.assertTrue(dispvm.features.get("internal", False))
            self.assertEqual(dispvm.name, "disp42")
            self.assertEqual(dispvm.template, self.appvm)
            self.assertEqual(dispvm.label, self.appvm.label)
            self.assertEqual(dispvm.auto_cleanup, True)
            mock_qube.name = dispvm.name
            mock_qube.features = dispvm.features
            mock_qube.unpause = self.mock_coro
            mock_qube.request_preload.return_value = dispvm
            mock_qube.is_preload_outdated.return_value = {}
            mock_qube.get_preload = mock.AsyncMock()
            fresh_dispvm = self.loop.run_until_complete(
                qubes.vm.dispvm.DispVM.from_appvm(self.appvm)
            )
            mock_domains.get_new_unused_dispid.assert_called_once_with()
        mock_start.assert_called_once_with()
        mock_makedirs.assert_called_once_with(
            "/var/lib/qubes/appvms/" + dispvm.name, mode=0o775, exist_ok=True
        )
        mock_symlink.assert_not_called()
        # Marking as preloaded is done on integration tests, checking if we
        # can use the same qube that was preloaded is enough for unit tests.
        self.assertEqual(dispvm.name, fresh_dispvm.name)

    @mock.patch("qubes.vm.qubesvm.QubesVM.start")
    @mock.patch("os.symlink")
    @mock.patch("os.makedirs")
    @mock.patch("qubes.storage.Storage")
    def test_003_from_appvm_preload_fill_gap(
        self,
        mock_storage,
        mock_makedirs,
        mock_symlink,
        mock_start,
    ):
        mock_storage.return_value.create.side_effect = self.mock_coro
        mock_start.side_effect = self.mock_coro
        self.appvm.template_for_dispvms = True
        self.appvm.features["supported-rpc.qubes.WaitForRunningSystem"] = True
        orig_getitem = self.app.domains.__getitem__
        with mock.patch("qubes.events.Emitter.fire_event_async") as mock_events:
            self.appvm.features["preload-dispvm-max"] = "1"
        with mock.patch.object(
            self.app, "domains", wraps=self.app.domains
        ) as mock_domains, mock.patch(
            "qubes.events.Emitter.fire_event_async"
        ) as mock_events:
            mock_events.assert_not_called()
            mock_qube = mock.Mock()
            mock_qube.template = self.appvm
            mock_qube.qrexec_timeout = self.appvm.qrexec_timeout
            mock_qube.preload_complete = mock.Mock(spec=asyncio.Event)
            mock_qube.preload_complete.is_set.return_value = True
            mock_qube.preload_complete.set = self.mock_coro
            mock_qube.preload_complete.clear = self.mock_coro
            mock_qube.preload_complete.wait = self.mock_coro
            mock_domains.configure_mock(
                **{
                    "get_new_unused_dispid": mock.Mock(return_value=42),
                    "__contains__.return_value": True,
                    "__getitem__.side_effect": lambda key: (
                        mock_qube if key == "disp42" else orig_getitem(key)
                    ),
                }
            )
            self.loop.run_until_complete(
                qubes.vm.dispvm.DispVM.from_appvm(self.appvm)
            )
            assert mock_events.mock_calls == [
                mock.call(
                    "domain-preload-dispvm-start",
                    reason=unittest.mock.ANY,
                    delay=unittest.mock.ANY,
                ),
                mock.call("domain-create-on-disk"),
            ]
        mock_symlink.assert_not_called()
        mock_makedirs.assert_called_once()

    def test_004_get_preload_max(self):
        self.assertEqual(qubes.vm.dispvm.get_preload_max(self.appvm), None)
        self.appvm.features["supported-rpc.qubes.WaitForRunningSystem"] = True
        self.appvm.features["preload-dispvm-max"] = 1
        self.assertEqual(qubes.vm.dispvm.get_preload_max(self.appvm), 1)
        self.assertEqual(qubes.vm.dispvm.get_preload_max(self.adminvm), None)
        self.adminvm.features["preload-dispvm-max"] = ""
        self.assertEqual(qubes.vm.dispvm.get_preload_max(self.adminvm), "")
        self.adminvm.features["preload-dispvm-max"] = 2
        self.assertEqual(qubes.vm.dispvm.get_preload_max(self.adminvm), 2)

    def test_005_get_preload_templates(self):
        get_preload_templates = qubes.vm.dispvm.get_preload_templates
        self.assertEqual(get_preload_templates(self.app), [])
        self.appvm.template_for_dispvms = True
        self.appvm_alt.template_for_dispvms = True
        self.assertEqual(get_preload_templates(self.app), [])

        self.appvm.features["supported-rpc.qubes.WaitForRunningSystem"] = True
        self.appvm_alt.features["supported-rpc.qubes.WaitForRunningSystem"] = (
            True
        )
        self.appvm.features["preload-dispvm-max"] = 1
        self.appvm_alt.features["preload-dispvm-max"] = 0
        self.assertEqual(get_preload_templates(self.app), [self.appvm])

        self.adminvm.features["preload-dispvm-max"] = ""
        # Still not default_dispvm
        self.appvm_alt.features["preload-dispvm-max"] = 1
        self.assertEqual(
            get_preload_templates(self.app), [self.appvm, self.appvm_alt]
        )

        with mock.patch.object(self.appvm, "fire_event_async"):
            self.app.default_dispvm = self.appvm
        self.assertEqual(get_preload_templates(self.app), [self.appvm_alt])

        self.app.default_dispvm = None
        self.adminvm.features["preload-dispvm-max"] = 1
        self.assertEqual(
            get_preload_templates(self.app), [self.appvm, self.appvm_alt]
        )

    def test_006_from_appvm_reject_not_allowed(self):
        with self.assertRaises(qubes.exc.QubesException):
            self.loop.run_until_complete(
                qubes.vm.dispvm.DispVM.from_appvm(self.appvm)
            )

    @unittest.skip("test is broken")
    def test_007_template_change(self):
        self.appvm.template_for_dispvms = True
        orig_getitem = self.app.domains.__getitem__
        with mock.patch.object(
            self.app, "domains", wraps=self.app.domains
        ) as mock_domains:
            mock_domains.configure_mock(
                **{
                    "get_new_unused_dispid": mock.Mock(return_value=42),
                    "__getitem__.side_effect": orig_getitem,
                }
            )
            dispvm = self.app.add_new_vm(
                qubes.vm.dispvm.DispVM, name="test-dispvm", template=self.appvm
            )

            dispvm.template = self.appvm
            self.loop.run_until_complete(dispvm.start())
            if not self.app.vmm.offline_mode:
                assert not dispvm.is_halted()
                with self.assertRaises(qubes.exc.QubesVMNotHaltedError):
                    dispvm.template = self.appvm
            with self.assertRaises(qubes.exc.QubesValueError):
                dispvm.template = qubes.property.DEFAULT
            self.loop.run_until_complete(dispvm.kill())
            dispvm.template = self.appvm

    def test_008_dvmtemplate_template_change(self):
        self.appvm.template_for_dispvms = True
        orig_domains = self.app.domains
        with mock.patch.object(
            self.app, "domains", wraps=self.app.domains
        ) as mock_domains:
            mock_domains.configure_mock(
                **{
                    "get_new_unused_dispid": mock.Mock(return_value=42),
                    "__getitem__.side_effect": orig_domains.__getitem__,
                    "__iter__.side_effect": orig_domains.__iter__,
                    "__setitem__.side_effect": orig_domains.__setitem__,
                }
            )
            self.app.add_new_vm(
                qubes.vm.dispvm.DispVM, name="test-dispvm", template=self.appvm
            )

            self.appvm.template = self.template
            with self.assertRaises(qubes.exc.QubesValueError):
                self.appvm.template = qubes.property.DEFAULT

    def test_009_dvmtemplate_allowed_change(self):
        self.appvm.template_for_dispvms = True
        orig_domains = self.app.domains
        with mock.patch.object(
            self.app, "domains", wraps=self.app.domains
        ) as mock_domains:
            mock_domains.configure_mock(
                **{
                    "get_new_unused_dispid": mock.Mock(return_value=42),
                    "__getitem__.side_effect": orig_domains.__getitem__,
                    "__iter__.side_effect": orig_domains.__iter__,
                    "__setitem__.side_effect": orig_domains.__setitem__,
                }
            )
            self.app.add_new_vm(
                qubes.vm.dispvm.DispVM, name="test-dispvm", template=self.appvm
            )

            with self.assertRaises(qubes.exc.QubesVMInUseError):
                self.appvm.template_for_dispvms = False

    def test_010_create_direct(self):
        self.appvm.template_for_dispvms = True
        orig_getitem = self.app.domains.__getitem__
        with mock.patch.object(
            self.app, "domains", wraps=self.app.domains
        ) as mock_domains:
            mock_domains.configure_mock(
                **{
                    "get_new_unused_dispid": mock.Mock(return_value=42),
                    "__getitem__.side_effect": orig_getitem,
                }
            )
            dispvm = self.app.add_new_vm(
                qubes.vm.dispvm.DispVM, name="test-dispvm", template=self.appvm
            )
            mock_domains.get_new_unused_dispid.assert_called_once_with()
        self.assertEqual(dispvm.name, "test-dispvm")
        self.assertEqual(dispvm.template, self.appvm)
        self.assertEqual(dispvm.label, self.appvm.label)
        self.assertEqual(dispvm.label, self.appvm.label)
        self.assertEqual(dispvm.auto_cleanup, False)

    def test_011_create_direct_generate_name(self):
        self.appvm.template_for_dispvms = True
        orig_getitem = self.app.domains.__getitem__
        with mock.patch.object(
            self.app, "domains", wraps=self.app.domains
        ) as mock_domains:
            mock_domains.configure_mock(
                **{
                    "get_new_unused_dispid": mock.Mock(return_value=42),
                    "__getitem__.side_effect": orig_getitem,
                }
            )
            dispvm = self.app.add_new_vm(
                qubes.vm.dispvm.DispVM, template=self.appvm
            )
            mock_domains.get_new_unused_dispid.assert_called_once_with()
        self.assertEqual(dispvm.name, "disp42")
        self.assertEqual(dispvm.template, self.appvm)
        self.assertEqual(dispvm.label, self.appvm.label)
        self.assertEqual(dispvm.auto_cleanup, False)

    def test_011_create_direct_reject(self):
        orig_getitem = self.app.domains.__getitem__
        with mock.patch.object(
            self.app, "domains", wraps=self.app.domains
        ) as mock_domains:
            mock_domains.configure_mock(
                **{
                    "get_new_unused_dispid": mock.Mock(return_value=42),
                    "__getitem__.side_effect": orig_getitem,
                }
            )
            with self.assertRaises(qubes.exc.QubesException):
                self.app.add_new_vm(
                    qubes.vm.dispvm.DispVM,
                    name="test-dispvm",
                    template=self.appvm,
                )
            self.assertFalse(mock_domains.get_new_unused_dispid.called)

    @mock.patch("os.symlink")
    @mock.patch("os.makedirs")
    def test_020_copy_storage_pool(self, _mock_makedirs, _mock_symlink):
        self.app.pools["alternative"] = qubes.tests.vm.appvm.TestPool(
            name="alternative"
        )
        self.appvm.template_for_dispvms = True
        self.loop.run_until_complete(self.template.create_on_disk())
        self.loop.run_until_complete(
            self.appvm.create_on_disk(pool="alternative")
        )
        orig_getitem = self.app.domains.__getitem__
        with mock.patch.object(
            self.app, "domains", wraps=self.app.domains
        ) as mock_domains:
            mock_domains.configure_mock(
                **{
                    "get_new_unused_dispid": mock.Mock(return_value=42),
                    "__getitem__.side_effect": orig_getitem,
                }
            )
            dispvm = self.app.add_new_vm(
                qubes.vm.dispvm.DispVM, name="test-dispvm", template=self.appvm
            )
            self.loop.run_until_complete(dispvm.create_on_disk())
        self.assertIs(dispvm.template, self.appvm)
        self.assertIs(
            dispvm.volumes["private"].pool, self.appvm.volumes["private"].pool
        )
        self.assertIs(
            dispvm.volumes["root"].pool, self.appvm.volumes["root"].pool
        )
        self.assertIs(
            dispvm.volumes["volatile"].pool,
            self.appvm.volumes["volatile"].pool,
        )
        self.assertFalse(dispvm.volumes["volatile"].ephemeral)

    def test_021_storage_template_change(self):
        self.appvm.template_for_dispvms = True
        orig_domains = self.app.domains
        with mock.patch.object(
            self.app, "domains", wraps=self.app.domains
        ) as mock_domains:
            mock_domains.configure_mock(
                **{
                    "get_new_unused_dispid": mock.Mock(return_value=42),
                    "__getitem__.side_effect": orig_domains.__getitem__,
                    "__iter__.side_effect": orig_domains.__iter__,
                    "__setitem__.side_effect": orig_domains.__setitem__,
                }
            )
            dispvm = self.app.add_new_vm(
                qubes.vm.dispvm.DispVM, name="test-dispvm", template=self.appvm
            )
            self.assertIs(
                dispvm.volume_config["root"]["source"],
                self.template.volumes["root"],
            )
            # create new mock, so new template will get different volumes
            self.app.pools["default"] = mock.Mock(
                **{"init_volume.return_value.pool": "default"}
            )
            template2 = qubes.vm.templatevm.TemplateVM(
                self.app, None, qid=3, name=qubes.tests.VMPREFIX + "template2"
            )
            self.app.domains[template2.name] = template2
            self.app.domains[template2] = template2
            self.appvm.template = template2

        self.assertFalse(dispvm.volume_config["root"]["save_on_stop"])
        self.assertTrue(dispvm.volume_config["root"]["snap_on_start"])
        self.assertNotEqual(
            dispvm.volume_config["root"]["source"],
            self.template.volumes["root"],
        )
        self.assertIs(
            dispvm.volume_config["root"]["source"], template2.volumes["root"]
        )
        self.assertIs(
            dispvm.volume_config["root"]["source"],
            self.appvm.volume_config["root"]["source"],
        )
        self.assertIs(
            dispvm.volume_config["private"]["source"],
            self.appvm.volumes["private"],
        )

    def test_022_storage_app_change(self):
        self.appvm.template_for_dispvms = True
        self.assertTrue(self.appvm.events_enabled)
        orig_domains = self.app.domains
        with mock.patch.object(
            self.app, "domains", wraps=self.app.domains
        ) as mock_domains:
            mock_domains.configure_mock(
                **{
                    "get_new_unused_dispid": mock.Mock(return_value=42),
                    "__getitem__.side_effect": orig_domains.__getitem__,
                    "__iter__.side_effect": orig_domains.__iter__,
                    "__setitem__.side_effect": orig_domains.__setitem__,
                }
            )
            vm = dispvm = self.app.add_new_vm(
                qubes.vm.dispvm.DispVM, name="test-dispvm", template=self.appvm
            )
            self.assertTrue(vm.events_enabled)
            # create new mock, so new template will get different volumes
            self.app.pools["default"] = mock.Mock(
                **{"init_volume.return_value.pool": "default"}
            )
            template2 = qubes.vm.templatevm.TemplateVM(
                self.app, None, qid=3, name=qubes.tests.VMPREFIX + "template2"
            )
            self.assertTrue(template2.events_enabled)
            self.app.domains[template2.name] = template2
            self.app.domains[template2] = template2
            app2 = qubes.vm.appvm.AppVM(
                self.app,
                None,
                qid=4,
                name=qubes.tests.VMPREFIX + "app2",
                template=template2,
            )
            self.assertTrue(app2.events_enabled)
            app2.template_for_dispvms = True
            self.app.domains[app2.name] = app2
            self.app.domains[app2] = app2
            dispvm.template = app2

        self.assertIs(vm, dispvm)
        self.assertFalse(vm.volume_config["root"]["save_on_stop"])
        self.assertTrue(vm.volume_config["root"]["snap_on_start"])
        self.assertFalse(vm.volume_config["private"]["save_on_stop"])
        self.assertTrue(vm.volume_config["private"]["snap_on_start"])
        self.assertNotEqual(
            vm.volume_config["root"]["source"], self.template.volumes["root"]
        )
        self.assertNotEqual(
            vm.volume_config["root"]["source"],
            self.appvm.volumes["root"].source,
        )
        self.assertNotEqual(
            vm.volume_config["private"]["source"],
            self.appvm.volumes["private"],
        )
        self.assertIs(
            vm.volume_config["root"]["source"], template2.volumes["root"]
        )
        self.assertIs(
            app2.volume_config["root"]["source"], template2.volumes["root"]
        )
        self.assertIs(
            vm.volume_config["private"]["source"], app2.volumes["private"]
        )

    @mock.patch("os.symlink")
    @mock.patch("os.makedirs")
    def test_023_inherit_ephemeral(self, _mock_makedirs, _mock_symlink):
        self.app.pools["alternative"] = qubes.tests.vm.appvm.TestPool(
            name="alternative"
        )
        self.appvm.template_for_dispvms = True
        self.loop.run_until_complete(self.template.create_on_disk())
        self.loop.run_until_complete(self.appvm.create_on_disk())
        self.appvm.volumes["volatile"].ephemeral = True
        orig_getitem = self.app.domains.__getitem__
        with mock.patch.object(
            self.app, "domains", wraps=self.app.domains
        ) as mock_domains:
            mock_domains.configure_mock(
                **{
                    "get_new_unused_dispid": mock.Mock(return_value=42),
                    "__getitem__.side_effect": orig_getitem,
                }
            )
            dispvm = self.app.add_new_vm(
                qubes.vm.dispvm.DispVM, name="test-dispvm", template=self.appvm
            )
            self.loop.run_until_complete(dispvm.create_on_disk())
        self.assertIs(dispvm.template, self.appvm)
        self.assertTrue(dispvm.volumes["volatile"].ephemeral)

    @mock.patch("os.symlink")
    @mock.patch("os.makedirs")
    def test_024_is_preload_outdated(self, _mock_makedirs, _mock_symlink):
        self.app.pools["alternative"] = qubes.tests.vm.appvm.TestPool(
            name="alternative"
        )
        self.appvm.template_for_dispvms = True
        self.loop.run_until_complete(self.template.create_on_disk())
        self.loop.run_until_complete(
            self.appvm.create_on_disk(pool="alternative")
        )
        self.appvm.features["supported-rpc.qubes.WaitForRunningSystem"] = True
        self.appvm.features["preload-dispvm-max"] = "1"
        orig_getitem = self.app.domains.__getitem__
        with mock.patch.object(
            self.app, "domains", wraps=self.app.domains
        ) as mock_domains:
            mock_qube = mock.Mock()
            mock_qube.template = self.appvm
            mock_domains.configure_mock(
                **{
                    "get_new_unused_dispid": mock.Mock(return_value=42),
                    "__contains__.return_value": True,
                    "__getitem__.side_effect": lambda key: (
                        mock_qube if key == "disp42" else orig_getitem(key)
                    ),
                }
            )
            dispvm = self.app.add_new_vm(
                qubes.vm.dispvm.DispVM, name="disp42", template=self.appvm
            )
            self.appvm.features["preload-dispvm"] = "disp42"

            self.loop.run_until_complete(dispvm.create_on_disk())

        with mock.patch.object(
            dispvm.volumes["root"], "is_outdated", return_value=False
        ), mock.patch.object(
            dispvm.volumes["private"], "is_outdated", return_value=False
        ), mock.patch.object(
            dispvm.volumes["volatile"], "is_outdated", return_value=False
        ), mock.patch.object(
            dispvm.volumes["kernel"], "is_outdated", return_value=False
        ):
            self.assertFalse(dispvm.is_preload_outdated())
            self.appvm.debug = not self.appvm.debug
            self.assertEqual(
                dispvm.is_preload_outdated(), {"properties": ["debug"]}
            )
            self.appvm.debug = not self.appvm.debug

            self.assertFalse(dispvm.is_preload_outdated())
            self.appvm_alt.provides_network = True
            self.assertFalse(dispvm.is_preload_outdated())
            self.appvm.netvm = self.appvm_alt
            self.assertIn("properties", dispvm.is_preload_outdated().keys())
            self.assertEqual(
                sorted(dispvm.is_preload_outdated()["properties"]),
                sorted(["netvm", "dns", "visible_netmask"]),
            )

    @mock.patch("os.symlink")
    @mock.patch("os.makedirs")
    @mock.patch("qubes.storage.Storage")
    def test_025_start_failure_unnamed_auto_cleanup(
        self, mock_storage, _mock_makedirs, _mock_symlink
    ):
        mock_storage.return_value.create.side_effect = self.mock_coro
        mock_storage.return_value.remove.side_effect = self.mock_coro
        self.appvm.template_for_dispvms = True
        dispvm = self.loop.run_until_complete(
            qubes.vm.dispvm.DispVM.from_appvm(self.appvm)
        )
        self.assertTrue(dispvm.auto_cleanup)
        self.assertIn(dispvm, self.app.domains)
        self.assertIn(dispvm.name, self.app.domains)

        with mock.patch.object(
            qubes.vm.qubesvm.QubesVM,
            "start",
            side_effect=qubes.exc.QubesMemoryError(dispvm),
        ), mock.patch.object(
            dispvm,
            "kill",
            side_effect=qubes.exc.QubesVMNotStartedError(dispvm),
        ), mock.patch.object(
            dispvm, "remove_from_disk", side_effect=self.mock_coro
        ) as mock_remove:
            with self.assertRaises(qubes.exc.QubesMemoryError):
                self.loop.run_until_complete(dispvm.start())
            mock_remove.assert_called_once_with()

        self.assertNotIn(dispvm, self.app.domains)
        self.assertNotIn(dispvm.name, self.app.domains)

    @mock.patch("os.symlink")
    @mock.patch("os.makedirs")
    @mock.patch("qubes.storage.Storage")
    def test_026_start_failure_named_preserved(
        self, mock_storage, _mock_makedirs, _mock_symlink
    ):
        mock_storage.return_value.create.side_effect = self.mock_coro
        mock_storage.return_value.remove.side_effect = self.mock_coro
        self.appvm.template_for_dispvms = True
        dispvm = self.app.add_new_vm(
            qubes.vm.dispvm.DispVM,
            name="test-named-disp",
            template=self.appvm,
            auto_cleanup=False,
        )
        self.loop.run_until_complete(dispvm.create_on_disk())
        self.assertFalse(dispvm.auto_cleanup)

        with mock.patch.object(
            qubes.vm.qubesvm.QubesVM,
            "start",
            side_effect=qubes.exc.QubesMemoryError(dispvm),
        ), mock.patch.object(
            dispvm,
            "kill",
            side_effect=qubes.exc.QubesVMNotStartedError(dispvm),
        ), mock.patch.object(
            dispvm, "remove_from_disk", side_effect=self.mock_coro
        ) as mock_remove:
            with self.assertRaises(qubes.exc.QubesMemoryError):
                self.loop.run_until_complete(dispvm.start())
            mock_remove.assert_not_called()

        self.assertIn(dispvm, self.app.domains)
        self.assertIn("test-named-disp", self.app.domains)

        # domain-shutdown leaves named disposables intact
        self.loop.run_until_complete(
            dispvm.on_domain_shutdown("domain-shutdown")
        )
        self.assertIn(dispvm, self.app.domains)

    @mock.patch("os.symlink")
    @mock.patch("os.makedirs")
    @mock.patch("qubes.storage.Storage")
    def test_027_cleanup_halted_unnamed_and_named(
        self, mock_storage, _mock_makedirs, _mock_symlink
    ):
        mock_storage.return_value.create.side_effect = self.mock_coro
        mock_storage.return_value.remove.side_effect = self.mock_coro
        self.appvm.template_for_dispvms = True
        unnamed = self.loop.run_until_complete(
            qubes.vm.dispvm.DispVM.from_appvm(self.appvm)
        )
        named = self.app.add_new_vm(
            qubes.vm.dispvm.DispVM,
            name="test-named-disp",
            template=self.appvm,
            auto_cleanup=False,
        )
        self.loop.run_until_complete(named.create_on_disk())

        for vm in (unnamed, named):
            # pylint: disable=protected-access
            vm._domain_stopped_future = asyncio.ensure_future(
                asyncio.sleep(0), loop=self.loop
            )
            with mock.patch.object(
                vm,
                "kill",
                side_effect=qubes.exc.QubesVMNotStartedError(vm),
            ), mock.patch.object(
                vm, "remove_from_disk", side_effect=self.mock_coro
            ) as mock_remove:
                self.loop.run_until_complete(vm.cleanup(force=True))
                mock_remove.assert_called_once_with()
            self.assertNotIn(vm, self.app.domains)
            # second cleanup() when already removed is a no-op
            self.loop.run_until_complete(vm.cleanup())

        # _delete_domain() tolerates missing app attribute
        # pylint: disable=protected-access
        orphan = object.__new__(qubes.vm.dispvm.DispVM)
        orphan._domain_stopped_future = None
        with mock.patch.object(orphan, "_preload_cleanup"):
            self.loop.run_until_complete(orphan._delete_domain())

    @mock.patch("os.symlink")
    @mock.patch("os.makedirs")
    @mock.patch("qubes.storage.Storage")
    def test_028_start_failure_already_removed_or_pending_stop(
        self, mock_storage, _mock_makedirs, _mock_symlink
    ):
        mock_storage.return_value.create.side_effect = self.mock_coro
        mock_storage.return_value.remove.side_effect = self.mock_coro
        self.appvm.template_for_dispvms = True
        dispvm = self.loop.run_until_complete(
            qubes.vm.dispvm.DispVM.from_appvm(self.appvm)
        )

        events = []

        async def pending_stop():
            await asyncio.sleep(0)
            events.append("stopped_done")
            raise qubes.exc.QubesException("stop handler error")

        stopped_fut = asyncio.ensure_future(pending_stop(), loop=self.loop)
        # pylint: disable=protected-access
        dispvm._domain_stopped_future = stopped_fut

        async def remove_coro():
            events.append("removed")

        with mock.patch.object(
            qubes.vm.qubesvm.QubesVM,
            "start",
            side_effect=qubes.exc.QubesVMError(dispvm, "boot failed"),
        ), mock.patch.object(
            dispvm,
            "kill",
            side_effect=qubes.exc.QubesVMNotStartedError(dispvm),
        ), mock.patch.object(
            dispvm, "remove_from_disk", side_effect=remove_coro
        ):
            with self.assertRaises(qubes.exc.QubesVMError):
                self.loop.run_until_complete(dispvm.start())

        self.assertIsInstance(stopped_fut.exception(), qubes.exc.QubesException)
        self.assertEqual(events, ["stopped_done", "removed"])
        self.assertNotIn(dispvm, self.app.domains)

        # If domain is already absent from app.domains when start() fails
        # (e.g., deleted via domain-shutdown during a late start failure),
        # start() must still propagate the exception.
        with mock.patch.object(
            qubes.vm.qubesvm.QubesVM,
            "start",
            side_effect=qubes.exc.QubesVMNotFoundError(dispvm.name),
        ):
            with self.assertRaises(qubes.exc.QubesVMNotFoundError):
                self.loop.run_until_complete(dispvm.start())

        # Firing domain-shutdown from inside _domain_stopped_future (handlers
        # run in their own task) must not deadlock, and domain-load cleans up
        # interrupted preloads.
        dispvm2 = self.loop.run_until_complete(
            qubes.vm.dispvm.DispVM.from_appvm(self.appvm)
        )
        with mock.patch.object(
            dispvm2, "remove_from_disk", side_effect=self.mock_coro
        ):

            async def run_shutdown():
                await dispvm2.fire_event_async("domain-shutdown")

            dispvm2._domain_stopped_future = asyncio.ensure_future(
                run_shutdown(), loop=self.loop
            )
            with mock.patch.object(
                dispvm2,
                "kill",
                side_effect=qubes.exc.QubesVMNotStartedError(dispvm2),
            ):
                self.loop.run_until_complete(
                    asyncio.wait_for(dispvm2.cleanup(), 10)
                )
        self.assertNotIn(dispvm2, self.app.domains)

        # Running named disposable cleanup() where kill() succeeds still
        # deletes the domain in finally, and start() failure where kill()
        # succeeds re-raises without inline deletion (handled by shutdown).
        named_running = self.app.add_new_vm(
            qubes.vm.dispvm.DispVM,
            name="test-named-running",
            template=self.appvm,
            auto_cleanup=False,
        )
        self.loop.run_until_complete(named_running.create_on_disk())
        with mock.patch.object(
            named_running, "kill", side_effect=self.mock_coro
        ), mock.patch.object(
            named_running, "remove_from_disk", side_effect=self.mock_coro
        ) as mock_remove:
            self.loop.run_until_complete(named_running.cleanup())
            mock_remove.assert_called_once_with()
        self.assertNotIn(named_running, self.app.domains)

        # If kill() fails unexpectedly on a running named disposable, cleanup()
        # must propagate the error without removing it from app.domains.
        named_kill_err = self.app.add_new_vm(
            qubes.vm.dispvm.DispVM,
            name="test-named-kill-err",
            template=self.appvm,
            auto_cleanup=False,
        )
        self.loop.run_until_complete(named_kill_err.create_on_disk())
        with mock.patch.object(
            named_kill_err,
            "kill",
            side_effect=qubes.exc.QubesVMError(named_kill_err, "kill failed"),
        ), mock.patch.object(
            named_kill_err, "remove_from_disk", side_effect=self.mock_coro
        ) as mock_remove:
            with self.assertRaises(qubes.exc.QubesVMError):
                self.loop.run_until_complete(named_kill_err.cleanup())
            mock_remove.assert_not_called()
        self.assertIn(named_kill_err, self.app.domains)

        dispvm3 = self.loop.run_until_complete(
            qubes.vm.dispvm.DispVM.from_appvm(self.appvm)
        )
        with mock.patch.object(
            qubes.vm.qubesvm.QubesVM,
            "start",
            side_effect=qubes.exc.QubesVMError(dispvm3, "late start failure"),
        ), mock.patch.object(
            dispvm3, "kill", side_effect=self.mock_coro
        ), mock.patch.object(
            dispvm3, "remove_from_disk", side_effect=self.mock_coro
        ) as mock_remove:
            with self.assertRaises(qubes.exc.QubesVMError):
                self.loop.run_until_complete(dispvm3.start())
            mock_remove.assert_not_called()

        dispvm3.features["preload-dispvm-in-progress"] = True
        self.app.vmm.offline_mode = False
        with mock.patch.object(
            dispvm3, "cleanup", side_effect=self.mock_coro
        ) as mock_cleanup:

            async def trigger_load():
                qubes.vm.mix.dvmtemplate.DVMTemplateMixin.on_domain_loaded(
                    self.appvm, "domain-load"
                )
                await asyncio.sleep(0)

            self.loop.run_until_complete(trigger_load())
            mock_cleanup.assert_called_once_with()

    def test_029_cleanup_waits_for_start(self):
        self.appvm.template_for_dispvms = True
        dispvm = self.app.add_new_vm(
            qubes.vm.dispvm.DispVM,
            name="test-disp",
            template=self.appvm,
            auto_cleanup=True,
        )
        with mock.patch.object(
            dispvm,
            "kill",
            side_effect=qubes.exc.QubesVMNotStartedError(dispvm),
        ) as mock_kill, mock.patch.object(
            dispvm, "remove_from_disk", side_effect=self.mock_coro
        ) as mock_remove:

            async def cleanup_during_start():
                async with dispvm.startup_lock:
                    cleanup = asyncio.ensure_future(dispvm.cleanup())
                    await asyncio.sleep(0)
                    mock_kill.assert_not_called()
                    self.assertIn(dispvm, self.app.domains)
                await cleanup

            self.loop.run_until_complete(cleanup_during_start())
            mock_remove.assert_called_once_with()
        self.assertNotIn(dispvm, self.app.domains)
