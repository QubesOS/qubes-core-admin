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

# pylint: disable=protected-access

import unittest
from unittest import mock

import asyncio
import socket
import threading

import qubes.events
import qubes.qmemman.client
import qubes.vm.dispvm
import qubes.vm.appvm
import qubes.vm.templatevm
import qubes.tests
import qubes.tests.vm
import qubes.tests.vm.appvm
from qubes.qmemman.client import QMemmanClient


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
        self.appvm.features["supported-rpc.qubes.WaitForSession"] = True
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
        self.appvm.features["supported-rpc.qubes.WaitForSession"] = True
        self.appvm.features["preload-dispvm-max"] = "1"
        orig_getitem = self.app.domains.__getitem__
        with mock.patch.object(
            self.app, "domains", wraps=self.app.domains
        ) as mock_domains:
            mock_qube = mock.Mock()
            mock_qube.template = mock_qube.active_template = self.appvm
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
        self.appvm.features["supported-rpc.qubes.WaitForSession"] = True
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
            mock_qube.template = mock_qube.active_template = self.appvm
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
        self.appvm.features["supported-rpc.qubes.WaitForSession"] = True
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
        self.appvm.features["supported-rpc.qubes.WaitForSession"] = True
        self.appvm_alt.features["supported-rpc.qubes.WaitForRunningSystem"] = (
            True
        )
        self.appvm_alt.features["supported-rpc.qubes.WaitForSession"] = True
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

    @mock.patch("qubes.vm.qubesvm.QubesVM.start")
    @mock.patch("os.symlink")
    @mock.patch("os.makedirs")
    def test_007_template_change(
        self,
        _mock_makedirs,
        _mock_symlink,
        mock_start,
    ):
        mock_start.side_effect = self.mock_coro
        self.appvm.template_for_dispvms = True
        self.appvm_alt.template_for_dispvms = True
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
            qubes.tests.vm.appvm.defer_tpl(
                self=self, qube=dispvm, template_alt=self.appvm_alt
            )
            dispvm = self.loop.run_until_complete(
                qubes.vm.dispvm.DispVM.from_appvm(self.appvm)
            )
            qubes.tests.vm.appvm.defer_tpl(
                self=self, qube=dispvm, template_alt=self.appvm_alt
            )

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
            # pylint: disable=attribute-defined-outside-init
            self.app.property_list = mock.Mock()
            self.app.property_list.return_value = []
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
            with self.assertRaises(qubes.exc.QubesValueError):
                self.app.add_new_vm(
                    qubes.vm.dispvm.DispVM,
                    name="test-dispvm",
                    template=self.appvm,
                )
            self.assertFalse(mock_domains.get_new_unused_dispid.called)

    def _remove_dispvm_from_disk(self):
        self.appvm.template_for_dispvms = True
        dispvm = self.app.add_new_vm(
            qubes.vm.dispvm.DispVM,
            name="test-dispvm",
            template=self.appvm,
            dispid=42,
        )
        self.addCleanup(dispvm.close)
        dispvm.storage = mock.Mock()
        dispvm.storage.remove = mock.AsyncMock()
        # pylint: disable=protected-access
        dispvm._domain_stopped_event_handled = True
        with mock.patch.object(
            dispvm, "is_halted", return_value=True
        ), mock.patch.object(
            dispvm, "fire_event_async", mock.AsyncMock()
        ), mock.patch(
            "shutil.rmtree"
        ), mock.patch.object(
            dispvm, "remove_logs"
        ) as mock_remove_logs:
            self.loop.run_until_complete(dispvm.remove_from_disk())
        return mock_remove_logs

    def test_012_no_logs_cleanup_from_dispvm_template(self):
        """no-logs-cleanup on the disposable template keeps the logs."""
        self.appvm.features["no-logs-cleanup"] = True
        self._remove_dispvm_from_disk().assert_not_called()

    def test_013_no_logs_cleanup_from_template(self):
        """no-logs-cleanup on the TemplateVM also keeps the logs."""
        self.template.features["no-logs-cleanup"] = True
        self._remove_dispvm_from_disk().assert_not_called()

    def test_014_no_logs_cleanup_overridden(self):
        """no-logs-cleanup false on the disposable template removes the logs."""
        self.template.features["no-logs-cleanup"] = True
        self.appvm.features["no-logs-cleanup"] = False
        self._remove_dispvm_from_disk().assert_called_once_with()

    def test_015_logs_cleanup_default(self):
        """Without no-logs-cleanup, the disposable's logs are removed."""
        self._remove_dispvm_from_disk().assert_called_once_with()

    @mock.patch("os.symlink")
    @mock.patch("os.makedirs")
    @mock.patch("qubes.storage.Storage")
    def test_012_allowed_reboots(
        self, mock_storage, _mock_makedirs, _mock_symlink
    ):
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
        self.assertEqual(dispvm.auto_cleanup, True)
        with self.assertRaises(qubes.exc.QubesPropertyValueError):
            dispvm.allowed_reboots = True
        dispvm.auto_cleanup = False
        dispvm.allowed_reboots = True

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

    def test_021_storage_deferred_template_change(self):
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
        self.assertFalse(dispvm.auto_cleanup)
        # create new mock, so new template will get different volumes
        self.app.pools["default"] = mock.Mock(
            **{"init_volume.return_value.pool": "default"}
        )
        template2 = qubes.vm.templatevm.TemplateVM(
            self.app, None, qid=3, name=qubes.tests.VMPREFIX + "template2"
        )
        self.app.domains[template2.name] = template2
        self.app.domains[template2] = template2
        with mock.patch.object(
            self.appvm, "get_power_state", return_value="Running"
        ):
            self.appvm.template = template2
        self.assertIs(
            dispvm.volume_config["root"]["source"],
            self.template.volumes["root"],
        )
        with mock.patch.object(
            self.appvm, "get_power_state", return_value="Halted"
        ):
            qubes.vm.appvm.apply_deferred_template(self.appvm)

        self.assertIs(self.appvm.active_template, template2)
        self.assertIs(
            dispvm.volume_config["root"]["source"], template2.volumes["root"]
        )
        self.assertIs(
            dispvm.volume_config["root"]["source"],
            self.appvm.volume_config["root"]["source"],
        )

    def test_021_storage_deferred_template_change_running_disp(self):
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
        self.assertFalse(dispvm.auto_cleanup)
        # create new mock, so new template will get different volumes
        self.app.pools["default"] = mock.Mock(
            **{"init_volume.return_value.pool": "default"}
        )
        template2 = qubes.vm.templatevm.TemplateVM(
            self.app, None, qid=3, name=qubes.tests.VMPREFIX + "template2"
        )
        self.app.domains[template2.name] = template2
        self.app.domains[template2] = template2
        with mock.patch.object(
            self.appvm, "get_power_state", return_value="Running"
        ):
            self.appvm.template = template2
        with mock.patch.object(
            self.appvm, "get_power_state", return_value="Halted"
        ), mock.patch.object(dispvm, "get_power_state", return_value="Running"):
            qubes.vm.appvm.apply_deferred_template(self.appvm)
        self.assertIs(self.appvm.active_template, template2)
        # running disposable keeps its volumes until shutdown
        self.assertIs(
            dispvm.volume_config["root"]["source"],
            self.template.volumes["root"],
        )
        with mock.patch.object(
            dispvm, "get_power_state", return_value="Halted"
        ):
            self.loop.run_until_complete(
                dispvm.on_domain_shutdown("domain-shutdown")
            )
        self.assertIs(
            dispvm.volume_config["root"]["source"], template2.volumes["root"]
        )

    def test_021_storage_deferred_template_change_running_disp_of_std(self):
        standalone = self.app.add_new_vm(
            qubes.vm.standalonevm.StandaloneVM,
            name="std",
        )
        standalone.template_for_dispvms = True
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
                qubes.vm.dispvm.DispVM, name="test-dispvm", template=standalone
            )
        self.assertFalse(dispvm.auto_cleanup)
        # create new mock, so new template will get different volumes
        self.app.pools["default"] = mock.Mock(
            **{"init_volume.return_value.pool": "default"}
        )
        standalone2 = self.app.add_new_vm(
            qubes.vm.standalonevm.StandaloneVM,
            name="std2",
        )
        standalone2.template_for_dispvms = True
        with mock.patch.object(
            qubes.vm.appvm, "template_changed_update_storage_tree"
        ) as mock_update_tree:
            with mock.patch.object(
                standalone, "get_power_state", return_value="Halted"
            ), mock.patch.object(
                dispvm, "get_power_state", return_value="Running"
            ):
                qubes.vm.appvm.apply_deferred_template(dispvm)
                mock_update_tree.assert_not_called()
            with mock.patch.object(
                standalone, "get_power_state", return_value="Halted"
            ), mock.patch.object(
                dispvm, "get_power_state", return_value="Halted"
            ):
                qubes.vm.appvm.apply_deferred_template(dispvm)
                mock_update_tree.assert_not_called()

        with mock.patch.object(
            qubes.vm.appvm, "template_changed_update_storage_tree"
        ), mock.patch.object(dispvm, "get_power_state", return_value="Running"):
            dispvm.template = standalone2
            mock_update_tree.assert_not_called()

        with mock.patch.object(
            qubes.vm.appvm, "template_changed_update_storage_tree"
        ) as mock_update_tree, mock.patch.object(
            dispvm, "get_power_state", return_value="Running"
        ):
            qubes.vm.appvm.apply_deferred_template(dispvm)
            mock_update_tree.assert_not_called()

        self.assertIs(dispvm.template, standalone2)
        self.assertIs(dispvm.active_template, standalone)
        # running disposable keeps its volumes until shutdown
        self.assertIs(
            dispvm.volume_config["root"]["source"],
            standalone.volumes["root"],
        )

        with mock.patch.object(
            dispvm, "get_power_state", return_value="Halted"
        ):
            self.loop.run_until_complete(
                dispvm.on_domain_shutdown("domain-shutdown")
            )
        self.assertIs(
            dispvm.volume_config["root"]["source"], standalone2.volumes["root"]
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

    def _create_dispvm(self, name="test-dispvm"):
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
                qubes.vm.dispvm.DispVM, name=name, template=self.appvm
            )
            self.loop.run_until_complete(dispvm.create_on_disk())
        return dispvm

    @mock.patch("os.symlink")
    @mock.patch("os.makedirs")
    def test_025_ephemeral_storage(self, _mock_makedirs, _mock_symlink):
        """Ephemeral-storage layout on the disposable, template unchanged"""
        self.app.pools["alternative"] = qubes.tests.vm.appvm.TestPool(
            name="alternative"
        )
        self.appvm.template_for_dispvms = True
        self.loop.run_until_complete(self.template.create_on_disk())
        self.loop.run_until_complete(self.appvm.create_on_disk())
        self.appvm.volumes["volatile"].pool = self.app.pools["alternative"]
        self.template.features["supported-feature.ephemeral-storage"] = True
        self.appvm.features["ephemeral-storage"] = True
        dispvm = self._create_dispvm()
        self.assertTrue(dispvm.has_ephemeral_storage)
        self.assertNotIn("ephemeral-storage", dispvm.features)
        self.assertFalse(dispvm.volumes["root"].rw)
        self.assertFalse(dispvm.volumes["private"].rw)
        self.assertTrue(dispvm.volumes["private"].snap_on_start)
        self.assertTrue(dispvm.volumes["volatile"].ephemeral)
        changes = dispvm.volumes["private-changes"]
        self.assertTrue(changes.rw)
        self.assertTrue(changes.ephemeral)
        self.assertFalse(changes.snap_on_start)
        self.assertFalse(changes.save_on_stop)
        self.assertEqual(changes.size, self.appvm.volumes["private"].size)
        self.assertIs(changes.pool, self.app.pools["alternative"])
        # the template itself is unchanged
        self.assertTrue(self.appvm.volumes["root"].rw)
        self.assertTrue(self.appvm.volumes["private"].rw)
        self.assertNotIn("private-changes", self.appvm.volumes)
        self.loop.run_until_complete(dispvm._update_ephemeral_storage())

    @mock.patch("os.symlink")
    @mock.patch("os.makedirs")
    def test_026_ephemeral_storage_off(self, _mock_makedirs, _mock_symlink):
        """Without the feature, the disposable keeps the usual layout"""
        self.appvm.template_for_dispvms = True
        self.loop.run_until_complete(self.template.create_on_disk())
        self.loop.run_until_complete(self.appvm.create_on_disk())
        dispvm = self._create_dispvm()
        self.assertFalse(dispvm.has_ephemeral_storage)
        self.assertNotIn("private-changes", dispvm.volumes)
        self.assertTrue(dispvm.volumes["private"].rw)
        self.loop.run_until_complete(dispvm._update_ephemeral_storage())

    def test_027_ephemeral_storage_unsupported(self):
        """Enabling the feature is refused if the template lacks support"""
        self.appvm.template_for_dispvms = True
        with self.assertRaises(qubes.exc.QubesValueError):
            self.appvm.features["ephemeral-storage"] = True
        self.assertNotIn("ephemeral-storage", self.appvm.features)
        # disabling is always allowed
        self.appvm.features["ephemeral-storage"] = ""

    @mock.patch("os.symlink")
    @mock.patch("os.makedirs")
    def test_028_ephemeral_storage_start_update(
        self, _mock_makedirs, _mock_symlink
    ):
        """Start applies the layout again, refuses once support is gone"""
        self.appvm.template_for_dispvms = True
        self.loop.run_until_complete(self.template.create_on_disk())
        self.loop.run_until_complete(self.appvm.create_on_disk())
        self.template.features["supported-feature.ephemeral-storage"] = True
        dispvm = self._create_dispvm()
        # feature enabled after the disposable was created
        self.appvm.features["ephemeral-storage"] = True
        self.assertFalse(dispvm.has_ephemeral_storage)
        self.loop.run_until_complete(dispvm._update_ephemeral_storage())
        self.assertTrue(dispvm.has_ephemeral_storage)
        changes = dispvm.volumes["private-changes"]
        self.assertEqual(changes.size, dispvm.volumes["private"].size)
        self.assertIs(changes.pool, dispvm.volumes["volatile"].pool)
        self.assertFalse(changes.snap_on_start)
        self.assertFalse(changes.save_on_stop)

        # a template change resets root and private
        qubes.vm.appvm.template_changed_update_storage(dispvm)
        self.assertFalse(dispvm.has_ephemeral_storage)
        self.loop.run_until_complete(dispvm._update_ephemeral_storage())
        self.assertTrue(dispvm.has_ephemeral_storage)
        self.assertIs(dispvm.volumes["private-changes"], changes)

        # template lost support
        del self.template.features["supported-feature.ephemeral-storage"]
        with self.assertRaisesRegex(qubes.exc.QubesException, "support"):
            self.loop.run_until_complete(dispvm._update_ephemeral_storage())

    @mock.patch("os.symlink")
    @mock.patch("os.makedirs")
    def test_029_ephemeral_storage_resize(self, _mock_makedirs, _mock_symlink):
        """Start grows private-changes after private was resized"""
        self.appvm.template_for_dispvms = True
        self.loop.run_until_complete(self.template.create_on_disk())
        self.loop.run_until_complete(self.appvm.create_on_disk())
        self.template.features["supported-feature.ephemeral-storage"] = True
        self.appvm.features["ephemeral-storage"] = True
        dispvm = self._create_dispvm()
        size = dispvm.volumes["private"].size
        dispvm.volumes["private"]._size = size * 2
        with mock.patch.object(
            dispvm.storage, "resize", side_effect=self.mock_coro
        ) as mock_resize:
            self.loop.run_until_complete(dispvm._update_ephemeral_storage())
        mock_resize.assert_called_once_with(
            dispvm.volumes["private-changes"], size * 2
        )

    @mock.patch("os.symlink")
    @mock.patch("os.makedirs")
    def test_030_ephemeral_storage_on_dispvm(
        self, _mock_makedirs, _mock_symlink
    ):
        """Feature set on the disposable itself applies on start"""
        self.appvm.template_for_dispvms = True
        self.loop.run_until_complete(self.template.create_on_disk())
        self.loop.run_until_complete(self.appvm.create_on_disk())
        dispvm = self._create_dispvm()
        with self.assertRaises(qubes.exc.QubesValueError):
            dispvm.features["ephemeral-storage"] = True
        self.assertNotIn("ephemeral-storage", dispvm.features)
        self.template.features["supported-feature.ephemeral-storage"] = True
        dispvm.features["ephemeral-storage"] = True
        self.assertNotIn("ephemeral-storage", self.appvm.features)
        self.loop.run_until_complete(dispvm._update_ephemeral_storage())
        self.assertTrue(dispvm.has_ephemeral_storage)
        self.assertNotIn("private-changes", self.appvm.volumes)

    @mock.patch("os.symlink")
    @mock.patch("os.makedirs")
    def test_031_ephemeral_storage_dispvm_overrides(
        self, _mock_makedirs, _mock_symlink
    ):
        """Disposable's own empty feature overrides its template's"""
        self.appvm.template_for_dispvms = True
        self.loop.run_until_complete(self.template.create_on_disk())
        self.loop.run_until_complete(self.appvm.create_on_disk())
        self.template.features["supported-feature.ephemeral-storage"] = True
        dispvm = self._create_dispvm()
        dispvm.features["ephemeral-storage"] = ""
        self.appvm.features["ephemeral-storage"] = True
        self.loop.run_until_complete(dispvm._update_ephemeral_storage())
        self.assertFalse(dispvm.has_ephemeral_storage)

    @mock.patch("os.symlink")
    @mock.patch("os.makedirs")
    def test_032_ephemeral_storage_disable(self, _mock_makedirs, _mock_symlink):
        """Start undoes the layout once the feature is removed"""
        self.appvm.template_for_dispvms = True
        self.loop.run_until_complete(self.template.create_on_disk())
        self.loop.run_until_complete(self.appvm.create_on_disk())
        self.template.features["supported-feature.ephemeral-storage"] = True
        self.appvm.features["ephemeral-storage"] = True
        dispvm = self._create_dispvm()
        self.assertTrue(dispvm.has_ephemeral_storage)
        changes = dispvm.volumes["private-changes"]
        del self.appvm.features["ephemeral-storage"]
        # works without support too
        del self.template.features["supported-feature.ephemeral-storage"]
        with mock.patch.object(
            changes, "remove", side_effect=self.mock_coro
        ) as mock_remove:
            self.loop.run_until_complete(dispvm._update_ephemeral_storage())
        mock_remove.assert_called_once_with()
        self.assertFalse(dispvm.has_ephemeral_storage)
        self.assertNotIn("private-changes", dispvm.volumes)
        self.assertNotIn("private-changes", dispvm.volume_config)
        self.assertTrue(dispvm.volumes["root"].rw)
        self.assertTrue(dispvm.volumes["private"].rw)

    @mock.patch("os.symlink")
    @mock.patch("os.makedirs")
    def test_033_ephemeral_storage_disable_partial(
        self, _mock_makedirs, _mock_symlink
    ):
        """Disabling an incomplete layout keeps the user's rw settings"""
        self.appvm.template_for_dispvms = True
        self.loop.run_until_complete(self.template.create_on_disk())
        self.loop.run_until_complete(self.appvm.create_on_disk())
        self.template.features["supported-feature.ephemeral-storage"] = True
        self.appvm.features["ephemeral-storage"] = True
        dispvm = self._create_dispvm()
        dispvm.volumes["private"].rw = True
        dispvm.volumes["root"].rw = False
        del self.appvm.features["ephemeral-storage"]
        with mock.patch.object(
            dispvm.volumes["private-changes"],
            "remove",
            side_effect=self.mock_coro,
        ):
            self.loop.run_until_complete(dispvm._update_ephemeral_storage())
        self.assertNotIn("private-changes", dispvm.volumes)
        self.assertFalse(dispvm.volumes["root"].rw)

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
        self.appvm.features["supported-rpc.qubes.WaitForSession"] = True
        self.appvm.features["preload-dispvm-max"] = "1"
        orig_getitem = self.app.domains.__getitem__
        with mock.patch.object(
            self.app, "domains", wraps=self.app.domains
        ) as mock_domains:
            mock_qube = mock.Mock()
            mock_qube.template = mock_qube.active_template = self.appvm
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

    def test_030_set_disposable_template(self):
        self.appvm.template_for_dispvms = True
        self.appvm_alt.template_for_dispvms = False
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
                qubes.vm.dispvm.DispVM,
                name="test-dispvm",
                template=self.appvm,
            )
        with self.assertRaises(qubes.exc.QubesPropertyValueError):
            dispvm.default_dispvm = self.appvm_alt
        with self.assertRaises(qubes.exc.QubesPropertyValueError):
            dispvm.management_dispvm = self.appvm_alt
        self.appvm_alt.template_for_dispvms = True
        dispvm.default_dispvm = self.appvm_alt
        dispvm.management_dispvm = self.appvm_alt

    def test_040_pre_paused_cancel_closes_qmemman(self) -> None:
        """A socket opened after a cancelled pre-pause request is closed"""
        started = threading.Event()
        gate = threading.Event()
        clients: list[QMemmanClient] = []

        def close_sockets() -> None:
            for client in clients:
                assert client.sock is not None
                client.sock.close()

        self.addCleanup(close_sockets)
        self.addCleanup(gate.set)

        def fake_send(  # pylint: disable=unused-argument
            client: QMemmanClient, data: str
        ) -> bool:
            started.set()
            gate.wait(5)
            client.sock = socket.socket(socket.AF_UNIX)
            clients.append(client)
            return True

        vm = mock.Mock(
            is_preload=True,
            maxmem=4000,
            preload_requested=False,
            preload_requested_event=asyncio.Event(),
            xid=1,
        )
        vm.name = "test-dispvm"

        async def request_during_pause() -> None:
            task = asyncio.create_task(
                qubes.vm.dispvm.DispVM.on_domain_pre_paused(
                    vm, "domain-pre-paused"
                )
            )
            await asyncio.to_thread(started.wait, 5)
            vm.preload_requested = True
            vm.preload_requested_event.set()
            with self.assertRaises(qubes.exc.QubesVMCancelledPauseError):
                await task
            gate.set()
            for _ in range(200):
                if (
                    clients
                    and clients[0].sock is not None
                    and clients[0].sock.fileno() == -1
                ):
                    break
                await asyncio.sleep(0.01)

        with mock.patch.object(
            qubes.qmemman.client.QMemmanClient,
            "_send",
            autospec=True,
            side_effect=fake_send,
        ):
            self.loop.run_until_complete(request_during_pause())
        self.assertEqual(len(clients), 1)
        assert clients[0].sock is not None
        self.assertEqual(
            clients[0].sock.fileno(), -1, "qmemman socket left open"
        )
