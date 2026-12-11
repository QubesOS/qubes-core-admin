# pylint: disable=protected-access

#
# The Qubes OS Project, https://www.qubes-os.org/
#
# Copyright (C) 2025  Benjamin Grande M. S. <ben.grande.b@gmail.com>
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

import os
import shutil
import asyncio
from unittest import mock

import qubes
import qubes.vm.qubesvm

import qubes.tests
import qubes.tests.vm
import qubes.tests.vm.appvm
import qubes.tests.vm.qubesvm
import qubes.vm.mix.dvmtemplate
import qubes.vm.standalonevm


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


class TC_00_DVMTemplateMixin(
    qubes.tests.vm.qubesvm.QubesVMTestsMixin,
    qubes.tests.QubesTestCase,
):
    def setUp(self):
        super().setUp()
        self.test_base_dir = "/tmp/qubes-test-dir"
        self.base_dir_patch = mock.patch.dict(
            qubes.config.system_path, {"qubes_base_dir": self.test_base_dir}
        )
        self.base_dir_patch2 = mock.patch(
            "qubes.config.qubes_base_dir", self.test_base_dir
        )
        self.base_dir_patch3 = mock.patch.dict(
            qubes.config.defaults["pool_configs"]["varlibqubes"],
            {"dir_path": self.test_base_dir},
        )
        self.skip_kernel_validation_patch = mock.patch(
            "qubes.app.validate_kernel", lambda obj, key, value: None
        )
        self.base_dir_patch.start()
        self.base_dir_patch2.start()
        self.base_dir_patch3.start()
        self.skip_kernel_validation_patch.start()
        self.app = qubes.Qubes("/tmp/qubes-test.xml", load=False)
        self.app.vmm = mock.Mock(spec=qubes.app.VMMConnection)
        self.app.load_initial_values()
        self.loop.run_until_complete(self.app.setup_pools())
        self.app.default_kernel = "1.0"
        self.app.default_netvm = None
        with qubes.tests.substitute_entry_points(
            "qubes.storage", "qubes.tests.storage"
        ):
            self.loop.run_until_complete(
                self.app.add_pool("test", driver="test")
            )
        self.app.default_pool = "varlibqubes"

        self.app.save = mock.Mock()
        self.app.vmm.offline_mode = True
        self.adminvm = self.app.domains[0]
        self.template = self.app.add_new_vm(
            qubes.vm.templatevm.TemplateVM, name="test-template", label="red"
        )
        self.template_alt = self.app.add_new_vm(
            qubes.vm.templatevm.TemplateVM,
            name="test-template-alt",
            label="red",
        )
        self.appvm = self.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name="test-vm",
            template=self.template,
            label="red",
        )
        self.appvm.template_for_dispvms = True
        self.appvm.features["qrexec"] = True
        self.appvm.features["gui"] = False
        self.appvm.features["supported-rpc.qubes.WaitForRunningSystem"] = True
        self.appvm.features["supported-rpc.qubes.WaitForSession"] = True
        self.app.default_dispvm = self.appvm
        self.addCleanup(self.cleanup_dispvm)
        self.emitter = qubes.tests.TestEmitter()

    def tearDown(self):
        try:
            os.unlink("/tmp/qubestest.xml")
        except:  # pylint: disable=bare-except
            pass
        self.base_dir_patch3.stop()
        self.base_dir_patch2.stop()
        self.base_dir_patch.stop()
        self.skip_kernel_validation_patch.stop()
        if os.path.exists(self.test_base_dir):
            shutil.rmtree(self.test_base_dir)
        self.app.default_dispvm = None
        del self.appvm
        del self.template
        del self.template_alt
        del self.adminvm
        self.app.close()
        del self.app
        del self.emitter
        super().tearDown()

    def cleanup_dispvm(self):
        if hasattr(self, "dispvm"):
            del self.dispvm
        if hasattr(self, "dispvm_alt"):
            del self.dispvm_alt

    async def mock_coro(self, *args, **kwargs):
        pass

    def test_010_dvm_preload_get_delay(self):
        cases = [
            (None, 0),
            (False, 0),
            ("0", 0),
            ("2", 2),
            ("10000", 10000),
            ("-1", -1),
            ("-3.14", -3.14),
        ]
        self.assertEqual(self.appvm.get_feat_preload_max(), 0)
        for value, expected_value in cases:
            with self.subTest(value=value, expected_value=expected_value):
                self.appvm.features["preload-dispvm-delay"] = value
                self.assertEqual(
                    self.appvm.get_feat_preload_delay(), expected_value
                )
        cases_invalid = ["a", ".2.", "1 1"]
        for value in cases_invalid:
            with self.subTest(value=value):
                with self.assertRaises(qubes.exc.QubesValueError):
                    self.appvm.features["preload-dispvm-delay"] = value

    def test_010_dvm_preload_get_max(self):
        cases = [
            (None, 0),
            (False, 0),
            ("0", 0),
            ("2", 2),
            ("10000", 10000),
        ]
        self.assertEqual(self.appvm.get_feat_preload_max(), 0)
        for value, expected_value in cases:
            with self.subTest(value=value, expected_value=expected_value):
                self.appvm.features["preload-dispvm-max"] = value
                self.assertEqual(
                    self.appvm.get_feat_preload_max(), expected_value
                )

        self.appvm.features["qrexec"] = False
        with self.assertRaises(qubes.exc.QubesValueError):
            self.appvm.features["preload-dispvm-max"] = "1"
        self.appvm.features["qrexec"] = True
        self.appvm.features["gui"] = False
        self.appvm.features["supported-rpc.qubes.WaitForRunningSystem"] = False
        self.appvm.features["supported-rpc.qubes.WaitForSession"] = False
        with self.assertRaises(qubes.exc.QubesValueError):
            self.appvm.features["preload-dispvm-max"] = "1"
        self.appvm.features["supported-rpc.qubes.WaitForRunningSystem"] = True
        with self.assertRaises(qubes.exc.QubesValueError):
            self.appvm.features["preload-dispvm-max"] = "1"
        self.appvm.features["supported-rpc.qubes.WaitForSession"] = True
        self.appvm.features["preload-dispvm-max"] = "1"
        cases_invalid = ["a", "-1", "1 1"]
        for value in cases_invalid:
            with self.subTest(value=value):
                with self.assertRaises(qubes.exc.QubesValueError):
                    self.appvm.features["preload-dispvm-max"] = value

        # Global setting from now on.
        if "preload-dispvm-max" in self.adminvm.features:
            del self.adminvm.features["preload-dispvm-max"]
        self.appvm.features["preload-dispvm-max"] = "1"
        self.assertEqual(self.appvm.get_feat_global_preload_max(), None)
        self.assertEqual(self.appvm.get_feat_preload_max(), 1)

        self.adminvm.features["preload-dispvm-max"] = ""
        self.appvm.features["preload-dispvm-max"] = "1"
        self.assertEqual(self.appvm.get_feat_global_preload_max(), 0)
        self.assertEqual(self.appvm.get_feat_preload_max(), 0)

        self.app.default_dispvm = None
        self.assertEqual(self.appvm.get_feat_global_preload_max(), 0)
        self.assertEqual(self.appvm.get_feat_preload_max(), 1)

    @mock.patch("os.symlink")
    @mock.patch("os.makedirs")
    @mock.patch("qubes.storage.Storage")
    def test_010_dvm_preload_get_list(
        self, mock_storage, mock_makedirs, mock_symlink
    ):
        mock_storage.return_value.create.side_effect = self.mock_coro
        mock_makedirs.return_value.create.side_effect = self.mock_coro
        mock_symlink.return_value.create.side_effect = self.mock_coro
        self.assertEqual(self.appvm.get_feat_preload(), [])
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
            self.appvm.features["preload-dispvm-max"] = "0"
            dispvm = self.loop.run_until_complete(
                qubes.vm.dispvm.DispVM.from_appvm(self.appvm)
            )
            with self.assertRaises(qubes.exc.QubesValueError):
                # over max
                self.appvm.features["preload-dispvm"] = f"{dispvm.name}"
            self.appvm.features["preload-dispvm-max"] = "2"
            cases_invalid = [
                f"{self.appvm}",  # not derived from wanted appvm
                f"{dispvm.name} {dispvm.name}",  # duplicate
            ]
            for value in cases_invalid:
                with self.subTest(value=value):
                    with self.assertRaises(qubes.exc.QubesValueError):
                        self.appvm.features["preload-dispvm"] = value

            cases = [
                (None, []),
                (False, []),
                ("", []),
                (f"{dispvm.name}", [dispvm.name]),
            ]
            for value, expected_value in cases:
                with self.subTest(value=value, expected_value=expected_value):
                    self.appvm.features["preload-dispvm"] = value
                    self.assertEqual(
                        self.appvm.get_feat_preload(), expected_value
                    )

    def test_010_dvm_preload_can(self):
        self.assertFalse(self.appvm.can_preload())
        self.appvm.features["preload-dispvm-max"] = 1
        cases = [
            ("", "", False),
            (0, "", False),
            (1, "", True),
        ]
        for preload_max, preload_list, expected_value in cases:
            with self.subTest(
                preload_max=preload_max,
                preload_list=preload_list,
                expected_value=expected_value,
            ):
                self.appvm.features["preload-dispvm-max"] = preload_max
                self.appvm.features["preload-dispvm"] = preload_list
                self.assertEqual(self.appvm.can_preload(), expected_value)

    @mock.patch(
        "qubes.vm.mix.dvmtemplate.DVMTemplateMixin.remove_preload_excess"
    )
    def test_011_dvm_preload_del_max(self, mock_remove_preload_excess):
        self.appvm.features["preload-dispvm-max"] = ""
        self.adminvm.features["preload-dispvm-max"] = ""
        del self.appvm.features["preload-dispvm-max"]
        mock_remove_preload_excess.assert_not_called()

        del self.adminvm.features["preload-dispvm-max"]
        self.appvm.features["preload-dispvm-max"] = ""
        del self.appvm.features["preload-dispvm-max"]
        mock_remove_preload_excess.assert_called_once_with(0, reason=mock.ANY)

    @mock.patch("qubes.events.Emitter.fire_event_async")
    def test_012_dvm_preload_set_max(self, mock_events):
        mock_events.side_effect = self.mock_coro
        self.appvm.features["preload-dispvm-max"] = "1"
        mock_events.assert_called_once_with(
            "domain-preload-dispvm-start", reason=mock.ANY
        )

        mock_events.reset_mock()
        self.app.default_dispvm = None
        self.appvm.template_for_dispvms = False
        self.appvm.features["preload-dispvm-max"] = "2"
        mock_events.assert_not_called()

    def test_013_dvm_preload_get_treshold(self):
        cases = [None, False, "0", "2", "1000"]
        self.assertEqual(self.appvm.get_feat_preload_threshold(), 0)
        for value in cases:
            with self.subTest(value=value):
                self.adminvm.features["preload-dispvm-threshold"] = value
                threshold = self.appvm.get_feat_preload_threshold()
                self.assertEqual(threshold, int(value or 0) * 1024**2)

    @mock.patch("qubes.events.Emitter.fire_event_async")
    @mock.patch(
        "qubes.vm.mix.dvmtemplate.DVMTemplateMixin.remove_preload_excess"
    )
    def test_030_dvm_preload_set_template(self, mock_remove, mock_events):
        # Don't try to preload if max is not set.
        mock_events.side_effect = self.mock_coro
        self.appvm.template = self.template_alt
        mock_events.assert_not_called()
        mock_remove.assert_called_once_with(0, reason=mock.ANY)

        # Try to remove and preload if max is set and template has changed.
        mock_remove.reset_mock()
        self.appvm.features["preload-dispvm-max"] = "1"
        mock_events.reset_mock()
        self.appvm.template = self.template
        mock_remove.assert_called_once_with(0, reason=mock.ANY)
        mock_events.assert_called_once_with(
            "domain-preload-dispvm-start", reason=mock.ANY
        )

        # Don't change anything if template hasn't changed.
        mock_remove.reset_mock()
        mock_events.reset_mock()
        self.appvm.template = self.template
        mock_remove.assert_not_called()
        mock_events.assert_not_called()

        self.dispvm = self.app.add_new_vm(
            qubes.vm.dispvm.DispVM,
            name="test-dispvm",
            template=self.appvm,
            label="red",
            dispid=42,
        )
        self.dispvm_alt = self.app.add_new_vm(
            qubes.vm.dispvm.DispVM,
            name="test-dispvm-alt",
            template=self.appvm,
            label="red",
            dispid=43,
        )

        # Preloads are refreshed if disposable template is halted.
        mock_remove.reset_mock()
        self.appvm.features["preload-dispvm-max"] = "1"
        self.appvm.features["preload-dispvm"] = self.dispvm.name
        with (
            mock.patch.object(self.dispvm, "is_running", return_value=True),
            mock.patch.object(self.dispvm_alt, "is_running", return_value=True),
        ):

            with (
                mock.patch.object(
                    self.appvm, "get_power_state", return_value="Halted"
                ),
                mock.patch.object(self.appvm, "is_running", return_value=False),
                mock.patch.object(self.appvm, "can_preload", return_value=True),
            ):
                self.appvm.template = self.template_alt
                self.assertEqual(self.appvm.template, self.template_alt)
                self.assertEqual(self.appvm.active_template, self.template_alt)
                mock_remove.assert_called_once_with(0, reason=mock.ANY)
                mock_events.assert_called_once_with(
                    "domain-preload-dispvm-start", reason=mock.ANY
                )
                mock_remove.reset_mock()
                mock_events.reset_mock()

            # Preloads are NOT refreshed if disposable template is running.
            with (
                mock.patch.object(
                    self.appvm, "get_power_state", return_value="Running"
                ),
                mock.patch.object(self.appvm, "is_running", return_value=True),
                mock.patch.object(
                    self.appvm, "can_preload", return_value=False
                ),
            ):
                self.appvm.template = self.template
                self.assertEqual(self.appvm.template, self.template)
                self.assertEqual(self.appvm.active_template, self.template_alt)
                mock_remove.assert_not_called()
                mock_events.assert_not_called()

    @mock.patch("qubes.events.Emitter.fire_event_async")
    @mock.patch(
        "qubes.vm.mix.dvmtemplate.DVMTemplateMixin.remove_preload_excess"
    )
    def test_040_dvm_preload_set_template_for_dispvms(
        self, mock_remove, mock_events
    ):
        # Remove preloads when disabling property.
        self.app.default_dispvm = None

        mock_events.side_effect = self.mock_coro
        self.appvm.template_for_dispvms = False
        mock_events.assert_not_called()
        mock_remove.assert_called_once_with(0, reason=mock.ANY)

        # Disabling again does nothing.
        mock_remove.reset_mock()
        self.appvm.template_for_dispvms = False
        mock_events.assert_not_called()
        mock_remove.assert_not_called()

        # Preload when enabling property.
        self.appvm.features["preload-dispvm-max"] = "1"
        mock_events.reset_mock()
        mock_remove.reset_mock()
        self.appvm.template_for_dispvms = True
        mock_remove.assert_not_called()
        mock_events.assert_called_once_with(
            "domain-preload-dispvm-start", reason=mock.ANY
        )

        # Enabling again does nothing.
        mock_events.reset_mock()
        mock_remove.reset_mock()
        self.appvm.template_for_dispvms = True
        mock_remove.assert_not_called()
        mock_events.assert_not_called()

        # Try to disable property if it has dependents.
        mock_events.reset_mock()
        self.dispvm = self.app.add_new_vm(
            qubes.vm.dispvm.DispVM,
            name="test-dispvm",
            template=self.appvm,
            label="red",
            dispid=42,
        )
        self.dispvm_alt = self.app.add_new_vm(
            qubes.vm.dispvm.DispVM,
            name="test-dispvm-alt",
            template=self.appvm,
            label="red",
            dispid=43,
        )
        with self.assertRaises(qubes.exc.QubesVMInUseError):
            self.appvm.template_for_dispvms = False
            mock_remove.assert_not_called()
            mock_events.assert_not_called()

        # Disabling property when not all dependents are preloads
        self.appvm.features["preload-dispvm-max"] = 1
        self.appvm.features["preload-dispvm"] = self.dispvm.name
        mock_events.reset_mock()
        mock_remove.reset_mock()
        with self.assertRaises(qubes.exc.QubesVMInUseError):
            self.appvm.template_for_dispvms = False
            mock_remove.assert_not_called()
            mock_events.assert_not_called()

        # Disabling property when all dependents are preloads
        self.appvm.features["preload-dispvm-max"] = 2
        mock_events.reset_mock()
        mock_remove.reset_mock()
        self.appvm.features["preload-dispvm"] = (
            self.dispvm.name + " " + self.dispvm_alt.name
        )
        mock_events.reset_mock()
        mock_remove.reset_mock()
        self.dispvm.default_dispvm = None
        self.dispvm_alt.default_dispvm = None
        del self.appvm.template_for_dispvms
        mock_remove.assert_called_once_with(0, reason=mock.ANY)
        mock_events.assert_not_called()

    def test_050_dvm_del_template_for_dispvms_used_by_system(self):
        for prop in ["default_dispvm", "management_dispvm"]:
            with self.subTest(prop=prop):
                self.appvm.template_for_dispvms = True
                setattr(self.app, prop, self.appvm)
                with self.assertRaises(qubes.exc.QubesVMInUseError):
                    self.appvm.template_for_dispvms = False
                setattr(self.app, prop, None)
                self.appvm.template_for_dispvms = False

    def test_051_dvm_del_template_for_dispvms_from_self(self):
        self.app.default_dispvm = None
        self.app.management_dispvm = None
        for prop in ["default_dispvm", "management_dispvm"]:
            with self.subTest(prop=prop):
                self.appvm.template_for_dispvms = True
                setattr(self.appvm, prop, self.appvm)
                self.appvm.template_for_dispvms = False
                setattr(self.appvm, prop, None)

    def test_052_dvm_del_template_for_dispvms_used_by_others(self):
        self.app.default_dispvm = None
        self.app.management_dispvm = None
        for prop in ["default_dispvm", "management_dispvm"]:
            with self.subTest(prop=prop):
                self.appvm.template_for_dispvms = True
                setattr(self.template, prop, self.appvm)
                with self.assertRaises(qubes.exc.QubesVMInUseError):
                    self.appvm.template_for_dispvms = False
                setattr(self.template, prop, None)
                self.appvm.template_for_dispvms = False
        with self.subTest(prop="template"):
            self.appvm.template_for_dispvms = True
            self.dispvm = self.app.add_new_vm(
                qubes.vm.dispvm.DispVM,
                name="test-dispvm",
                template=self.appvm,
                label="red",
                dispid=42,
            )
            for remove_prop in ["default_dispvm", "management_dispvm"]:
                setattr(self.dispvm, remove_prop, None)
            with self.assertRaises(qubes.exc.QubesVMInUseError):
                self.appvm.template_for_dispvms = False
            del self.app.domains[self.dispvm]
            self.appvm.template_for_dispvms = False

    def test_060_icon(self):
        self.app.default_dispvm = None
        self.app.management_dispvm = None
        standalonevm = self.app.add_new_vm(
            qubes.vm.standalonevm.StandaloneVM,
            name="test-standalone",
            label="green",
        )
        for vm, icon in (
            (self.appvm, "appvm-red"),
            (standalonevm, "standalonevm-green"),
        ):
            with self.subTest(vm=vm.name):
                reset_icon = mock.Mock(return_value=None)
                vm.add_handler("property-reset:icon", reset_icon)
                vm.template_for_dispvms = False
                reset_icon.reset_mock()

                vm.template_for_dispvms = True
                self.assertEqual(vm.icon, "templatevm-" + vm.label.name)
                reset_icon.assert_called_once()
                reset_icon.reset_mock()

                vm.template_for_dispvms = True
                reset_icon.assert_not_called()

                del vm.template_for_dispvms
                self.assertEqual(vm.icon, icon)
                reset_icon.assert_called_once()
                reset_icon.reset_mock()

                vm.template_for_dispvms = False
                reset_icon.assert_not_called()

    def test_100_get_preload_templates(self):
        print(qubes.vm.dispvm.get_preload_templates(self.app))
        self.appvm.features["supported-rpc.qubes.WaitForRunningSystem"] = True
        self.appvm.features["supported-rpc.qubes.WaitForSession"] = True
        self.appvm.features["preload-dispvm-max"] = 1
        self.assertEqual(qubes.vm.dispvm.get_preload_max(self.appvm), 1)

    def test_060_refresh_outdated_preload_skip_check(self):
        preload = mock.Mock(is_preload=True, cleanup=mock.AsyncMock())
        preload.name = "preload"
        other = mock.Mock(is_preload=False, cleanup=mock.AsyncMock())
        other.name = "other"
        domains = mock.MagicMock()
        domains.__getitem__.side_effect = lambda qube: qube
        with (
            mock.patch.object(self.app, "domains", domains),
            mock.patch.object(
                type(self.appvm),
                "dispvms",
                new_callable=mock.PropertyMock,
                return_value=iter([preload, other]),
            ),
            mock.patch.object(
                self.appvm, "remove_preload_from_list"
            ) as mock_remove,
            mock.patch.object(
                self.appvm, "fire_event_async", new_callable=mock.AsyncMock
            ),
        ):
            self.appvm.refresh_outdated_preload(skip_check=True)
            self.loop.run_until_complete(asyncio.sleep(0.01))
        self.assertEqual(mock_remove.call_args.args[0], ["preload"])
        preload.cleanup.assert_awaited_once()
        other.cleanup.assert_not_called()

    def test_061_refresh_outdated_preload_firewall_tags(self):
        other = self.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name="test-vm-other",
            template=self.template,
            label="red",
        )
        for qube, expected in ((self.appvm, 1), (other, 0)):
            with (
                self.subTest(qube=qube.name),
                mock.patch.object(qube, "refresh_outdated_preload") as refresh,
            ):
                qube.fire_event("firewall-changed")
                qube.tags.add("allow-net")
                qube.tags.remove("allow-net")
                qube.tags.add("created-by-dom0")
                qube.tags.add("guivm-dom0")
                self.assertEqual(
                    refresh.mock_calls, [mock.call(delay=30)] * 3 * expected
                )
