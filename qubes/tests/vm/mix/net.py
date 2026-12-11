# pylint: disable=protected-access

#
# The Qubes OS Project, https://www.qubes-os.org/
#
# Copyright (C) 2014-2016  Joanna Rutkowska <joanna@invisiblethingslab.com>
# Copyright (C) 2014-2016  Wojtek Porczyk <woju@invisiblethingslab.com>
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
import ipaddress
import os
import shutil
import tempfile
import types
from unittest import mock
from unittest.mock import patch

import qubes
import qubes.api.admin
import qubes.firewall
import qubes.vm.dispvm
import qubes.vm.mix.net
import qubes.vm.qubesvm

import qubes.tests
import qubes.tests.vm.qubesvm
from qubes.vm.mix.net import vmid_to_ipv4


class TC_00_NetVMMixin(
    qubes.tests.vm.qubesvm.QubesVMTestsMixin, qubes.tests.QubesTestCase
):
    def setUp(self):
        super().setUp()
        self.app = qubes.tests.vm.TestApp()
        self.app.vmm.offline_mode = True

    def setup_netvms(self, vm):
        # usage of QubesVM here means that those tests should be after
        # testing properties used here
        self.netvm1 = qubes.vm.qubesvm.QubesVM(
            self.app,
            None,
            qid=2,
            name=qubes.tests.VMPREFIX + "netvm1",
            provides_network=True,
            netvm=None,
        )
        self.netvm2 = qubes.vm.qubesvm.QubesVM(
            self.app,
            None,
            qid=3,
            name=qubes.tests.VMPREFIX + "netvm2",
            provides_network=True,
            netvm=None,
        )
        self.nonetvm = qubes.vm.qubesvm.QubesVM(
            self.app, None, qid=4, name=qubes.tests.VMPREFIX + "nonet"
        )
        self.app.domains = qubes.app.VMCollection(self.app)
        for domain in (vm, self.netvm1, self.netvm2, self.nonetvm):
            self.app.domains._dict[domain.qid] = domain
        self.app.default_netvm = self.netvm1
        self.addCleanup(self.cleanup_netvms)

    def cleanup_netvms(self):
        self.netvm1.close()
        self.netvm2.close()
        self.nonetvm.close()
        try:
            self.app.domains.close()
        except AttributeError:
            pass
        del self.netvm1
        del self.netvm2
        del self.nonetvm
        del self.app.default_netvm

    @qubes.tests.skipUnlessDom0
    def test_140_netvm(self):
        vm = self.get_vm()
        self.setup_netvms(vm)
        self.assertPropertyDefaultValue(vm, "netvm", self.app.default_netvm)
        self.assertPropertyValue(
            vm, "netvm", self.netvm2, self.netvm2, self.netvm2.name
        )
        del vm.netvm
        self.assertPropertyDefaultValue(vm, "netvm", self.app.default_netvm)
        self.assertPropertyValue(
            vm, "netvm", self.netvm2.name, self.netvm2, self.netvm2.name
        )
        self.assertPropertyValue(vm, "netvm", None, None, "")

    def test_141_netvm_invalid(self):
        vm = self.get_vm()
        self.setup_netvms(vm)
        self.assertPropertyInvalidValue(vm, "netvm", "invalid")
        self.assertPropertyInvalidValue(vm, "netvm", 123)

    def test_142_netvm_netvm(self):
        vm = self.get_vm()
        self.setup_netvms(vm)
        self.assertPropertyInvalidValue(vm, "netvm", self.nonetvm)

    def test_143_netvm_loopback(self):
        vm = self.get_vm()
        self.app.domains = {1: vm, vm: vm}
        self.addCleanup(self.app.domains.clear)
        self.assertPropertyInvalidValue(vm, "netvm", vm)

    def test_144_netvm_loopback2(self):
        vm = self.get_vm()
        self.setup_netvms(vm)
        vm.netvm = None
        self.netvm2.netvm = self.netvm1
        vm.provides_network = True
        self.netvm1.netvm = vm
        self.assertPropertyInvalidValue(vm, "netvm", self.netvm2)

    def test_145_netvm_change(self):
        vm = self.get_vm()
        self.setup_netvms(vm)
        with (
            patch("qubes.vm.qubesvm.QubesVM.is_running", lambda x: True),
            patch("qubes.vm.mix.net.NetVMMixin.attach_network") as mock_attach,
            patch("qubes.vm.mix.net.NetVMMixin.detach_network") as mock_detach,
            patch("qubes.vm.qubesvm.QubesVM.update_qdb_netvm_entries"),
        ):

            with self.subTest("setting netvm to none"):
                vm.netvm = None
                mock_detach.assert_called_once()
                mock_attach.assert_not_called()
                mock_detach.reset_mock()

            with self.subTest("connecting netvm again"):
                vm.netvm = self.netvm1
                mock_detach.assert_not_called()
                mock_attach.assert_called_once()
                mock_attach.reset_mock()

            with self.subTest("changing netvm"):
                vm.netvm = self.netvm2
                mock_detach.assert_called_once()
                mock_attach.assert_called_once()
                mock_detach.reset_mock()
                mock_attach.reset_mock()

            with self.subTest("resetting netvm to default"):
                del vm.netvm
                mock_detach.assert_called_once()
                mock_attach.assert_called_once()
                mock_detach.reset_mock()
                mock_attach.reset_mock()

    def test_146_netvm_defer(self):
        # pylint: disable=too-many-statements
        vm = self.get_vm()
        self.setup_netvms(vm)
        with (
            patch("qubes.vm.qubesvm.QubesVM.is_running", lambda x: True),
            patch("qubes.vm.qubesvm.QubesVM.is_paused", lambda x: True),
            patch("qubes.vm.mix.net.NetVMMixin.attach_network") as mock_attach,
            patch("qubes.vm.mix.net.NetVMMixin.detach_network") as mock_detach,
            patch("qubes.vm.qubesvm.QubesVM.update_qdb_netvm_entries"),
            patch("qubes.vm.qubesvm.QubesVM.run_service_for_stdio"),
        ):

            with self.subTest("try to apply deferred netvm when not set"):
                with patch(
                    "qubes.vm.qubesvm.QubesVM.is_paused", lambda x: False
                ):
                    self.loop.run_until_complete(vm.apply_deferred_netvm())
                    mock_detach.assert_not_called()
                    mock_attach.assert_not_called()
            mock_detach.reset_mock()
            mock_attach.reset_mock()

            with self.subTest("changing netvm and restoring original netvm"):
                original_netvm = vm.netvm.name
                vm.netvm = vm.netvm
                mock_detach.assert_not_called()
                mock_attach.assert_not_called()
                self.assertEqual(
                    vm.features.get("deferred-netvm-original", None),
                    original_netvm,
                )
                with patch(
                    "qubes.vm.qubesvm.QubesVM.is_paused", lambda x: False
                ):
                    self.loop.run_until_complete(vm.apply_deferred_netvm())
                self.assertEqual(
                    vm.features.get("deferred-netvm-original", None), None
                )
                mock_detach.assert_called()
                mock_attach.assert_called()
                with patch(
                    "qubes.vm.qubesvm.QubesVM.is_paused", lambda x: False
                ):
                    vm.netvm = vm.netvm
            mock_detach.reset_mock()
            mock_attach.reset_mock()

            original_netvm = vm.netvm.name
            with self.subTest(
                "changing netvm and restoring original netvm from none"
            ):
                with patch(
                    "qubes.vm.qubesvm.QubesVM.is_paused", lambda x: False
                ):
                    vm.netvm = None
                mock_detach.reset_mock()
                mock_attach.reset_mock()
                vm.netvm = original_netvm
                mock_detach.assert_not_called()
                mock_attach.assert_not_called()
                self.assertEqual(
                    vm.features.get("deferred-netvm-original", None),
                    "",
                )
                vm.netvm = None
                self.assertEqual(
                    vm.features.get("deferred-netvm-original", None), ""
                )
                mock_detach.assert_not_called()
                mock_attach.assert_not_called()
                with patch(
                    "qubes.vm.qubesvm.QubesVM.is_paused", lambda x: False
                ):
                    self.loop.run_until_complete(vm.apply_deferred_netvm())
                self.assertEqual(
                    vm.features.get("deferred-netvm-original", None), None
                )
                mock_detach.assert_called()
                mock_attach.assert_not_called()

            with patch("qubes.vm.qubesvm.QubesVM.is_paused", lambda x: False):
                vm.netvm = original_netvm
            mock_detach.reset_mock()
            mock_attach.reset_mock()

            with self.subTest("changing netvm"):
                original_netvm = vm.netvm.name
                vm.netvm = self.netvm2
                mock_detach.assert_not_called()
                mock_attach.assert_not_called()
                self.assertEqual(
                    vm.features.get("deferred-netvm-original", None),
                    original_netvm,
                )
                with patch(
                    "qubes.vm.qubesvm.QubesVM.is_paused", lambda x: False
                ):
                    self.loop.run_until_complete(vm.apply_deferred_netvm())
                self.assertEqual(
                    vm.features.get("deferred-netvm-original", None), None
                )
                mock_detach.assert_called()
                mock_attach.assert_called()

            mock_detach.reset_mock()
            mock_attach.reset_mock()
            with self.subTest("setting netvm to none"):
                original_netvm = vm.netvm.name
                vm.netvm = None
                mock_detach.assert_not_called()
                mock_attach.assert_not_called()
                self.assertEqual(
                    vm.features.get("deferred-netvm-original", None),
                    original_netvm,
                )
                with patch(
                    "qubes.vm.qubesvm.QubesVM.is_paused", lambda x: False
                ):
                    self.loop.run_until_complete(vm.apply_deferred_netvm())
                self.assertEqual(
                    vm.features.get("deferred-netvm-original", None), None
                )
                mock_detach.assert_called()
                mock_attach.assert_not_called()

            mock_detach.reset_mock()
            mock_attach.reset_mock()
            with self.subTest("resetting netvm to default"):
                original_netvm = vm.netvm.name if vm.netvm else ""
                del vm.netvm
                mock_detach.assert_not_called()
                mock_attach.assert_not_called()
                self.assertEqual(
                    vm.features.get("deferred-netvm-original", None),
                    original_netvm,
                )
                with patch(
                    "qubes.vm.qubesvm.QubesVM.is_paused", lambda x: False
                ):
                    self.loop.run_until_complete(vm.apply_deferred_netvm())
                self.assertEqual(
                    vm.features.get("deferred-netvm-original", None), None
                )
                mock_detach.assert_called()
                mock_attach.assert_called_once()

            mock_detach.reset_mock()
            mock_attach.reset_mock()
            with self.subTest("skip apply of preload"):
                original_netvm = vm.netvm.name
                vm.is_preload = True
                vm.netvm = self.netvm2
                mock_detach.assert_not_called()
                mock_attach.assert_not_called()
                self.assertEqual(
                    vm.features.get("deferred-netvm-original", None),
                    original_netvm,
                )
                with patch(
                    "qubes.vm.qubesvm.QubesVM.is_paused", lambda x: False
                ):
                    self.loop.run_until_complete(vm.apply_deferred_netvm())
                self.assertEqual(
                    vm.features.get("deferred-netvm-original", None),
                    original_netvm,
                )
                mock_detach.assert_not_called()
                mock_attach.assert_not_called()
            vm.is_preload = False
            del vm.features["deferred-netvm-original"]

    def test_150_ip(self):
        vm = self.get_vm()
        self.setup_netvms(vm)
        self.assertPropertyDefaultValue(
            vm, "ip", ipaddress.IPv4Address("10.137.0." + str(vm.qid))
        )
        vm.ip = "192.168.1.1"
        self.assertEqual(vm.ip, ipaddress.IPv4Address("192.168.1.1"))

    def test_151_ip_invalid(self):
        vm = self.get_vm()
        self.setup_netvms(vm)
        self.assertPropertyInvalidValue(vm, "ip", "abcd")
        self.assertPropertyInvalidValue(vm, "ip", "a.b.c.d")
        self.assertPropertyInvalidValue(vm, "ip", "1111.2222.3333.4444")
        # TODO: implement and add here: 0.0.0.0, 333.333.333.333

    def test_160_ip6(self):
        vm = self.get_vm()
        self.setup_netvms(vm)
        self.assertPropertyDefaultValue(vm, "ip6", None)
        vm.netvm.features["ipv6"] = True
        self.assertPropertyDefaultValue(
            vm,
            "ip6",
            ipaddress.IPv6Address(
                "{}::a89:{:x}".format(qubes.config.qubes_ipv6_prefix, vm.qid)
            ),
        )
        vm.ip6 = "abcd:efff::1"
        self.assertEqual(vm.ip6, ipaddress.IPv6Address("abcd:efff::1"))

    def test_161_ip6_invalid(self):
        vm = self.get_vm()
        self.setup_netvms(vm)
        vm.netvm.features["ipv6"] = True
        self.assertPropertyInvalidValue(vm, "ip", "zzzz")
        self.assertPropertyInvalidValue(
            vm, "ip", "1:2:3:4:5:6:7:8:0:a:b:c:d:e:f:0"
        )

    def test_170_provides_network_netvm(self):
        vm = self.get_vm()
        vm2 = self.get_vm("test2", qid=3)
        self.assertPropertyDefaultValue(vm, "provides_network", False)
        self.assertPropertyInvalidValue(vm2, "netvm", vm)
        self.assertPropertyValue(vm, "provides_network", True, True, "True")
        self.assertPropertyValue(vm2, "netvm", vm, vm, "test-inst-test")
        # used by other vm
        self.assertPropertyInvalidValue(vm, "provides_network", False)
        self.assertPropertyValue(vm2, "netvm", None, None, "")
        self.assertPropertyValue(vm2, "netvm", "", None, "")
        self.assertPropertyValue(vm, "provides_network", False, False, "False")

    @patch("qubes.vm.qubesvm.QubesVM.libvirt_domain")
    @patch("qubes.vm.qubesvm.QubesVM.is_halted", return_value=False)
    def test_180_shutdown(self, mock_halted, mock_shutdown):
        # pylint: disable=unused-argument
        vm = self.get_vm()
        self.setup_netvms(vm)
        with patch.object(vm, "is_running", return_value=True):
            vm.is_preload = False
            with self.assertRaises(qubes.exc.QubesVMInUseError):
                self.loop.run_until_complete(vm.netvm.shutdown())
            vm.is_preload = True
            mock_proc = mock.AsyncMock()
            mock_proc.communicate.return_value = (b"", None)
            mock_proc.wait.return_value = 0
            mock_proc.returncode = 0
            with (
                patch.object(vm.app, "vmm") as mock_vmm,
                patch("asyncio.create_subprocess_exec", return_value=mock_proc),
            ):
                mock_vmm.is_xen = True
                self.loop.run_until_complete(vm.netvm.shutdown())

    def test_200_vmid_to_ipv4(self):
        testcases = (
            (1, "0.1"),
            (2, "0.2"),
            (254, "0.254"),
            (255, "1.1"),
            (256, "1.2"),
            (257, "1.3"),
            (508, "1.254"),
            (509, "2.1"),
            (510, "2.2"),
            (511, "2.3"),
            (512, "2.4"),
            (513, "2.5"),
            (0xFE00, "255.254"),
        )
        for vmid, ip in testcases:
            with self.subTest(str(vmid)):
                self.assertEqual(
                    ipaddress.IPv4Address("1.1." + ip),
                    vmid_to_ipv4("1.1", vmid),
                )

        error_cases = (
            0,
            0xFE01,
        )
        for vmid in error_cases:
            with self.subTest(str(vmid)):
                with self.assertRaisesRegex(ValueError, "vmid out of range"):
                    vmid_to_ipv4("1.1", vmid)


class TC_10_DuplicateAddress(qubes.tests.QubesTestCase):
    """Qubes sharing an IP address on one NetVM

    Halted qubes may share an address (a qube and its clone), but two qubes
    that are not halted may not, and a halted qube never touches the
    firewall rules of a running qube with the same address.
    """

    def setUp(self):
        super().setUp()
        self.base_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.base_dir)
        self.store = os.path.join(self.base_dir, "qubes.xml")
        orig_set_power_state = qubes.vm.qubesvm.QubesVM.set_power_state

        def set_power_state(vm):
            # offline mode would reset the state set by the test
            # pylint: disable=protected-access
            if vm._power_state is None:
                orig_set_power_state(vm)

        for p in (
            patch("qubes.config.qubes_base_dir", self.base_dir),
            patch.dict(
                qubes.config.system_path, {"qubes_base_dir": self.base_dir}
            ),
            patch.dict(
                qubes.config.defaults["pool_configs"]["varlibqubes"],
                {"dir_path": self.base_dir},
            ),
            patch.object(
                qubes.vm.qubesvm.QubesVM, "set_power_state", set_power_state
            ),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.app = qubes.Qubes.create_empty_store(self.store, offline_mode=True)
        self.addCleanup(self.close_app)
        self.app.default_kernel = ""
        self.app.default_netvm = None
        self.template = self.app.add_new_vm(
            "TemplateVM", name="test-template", label="red"
        )
        self.app.default_template = self.template
        self.netvm1 = self.add_vm("test-net1", provides_network=True)
        self.netvm2 = self.add_vm("test-net2", provides_network=True)
        self.netvm1.netvm = None
        self.netvm2.netvm = None
        self.vm1 = self.add_vm("test-vm1", netvm=self.netvm1)
        self.vm2 = self.add_vm("test-vm2", netvm=self.netvm1)
        self.qdb = {}
        self.qdb_mock = mock.Mock()
        self.qdb_mock.write.side_effect = self.qdb.__setitem__
        self.qdb_mock.rm.side_effect = self.qdb_rm
        for netvm in (self.netvm1, self.netvm2):
            self.set_state(netvm, "Running")
            for p in (
                patch.object(netvm, "_qdb_connection", self.qdb_mock),
                patch.object(netvm, "is_running", return_value=True),
                patch.object(netvm, "log"),
            ):
                p.start()
                self.addCleanup(p.stop)

    def add_vm(self, name, **kwargs):
        vm = self.app.add_new_vm(
            "AppVM", name=name, template=self.template, label="red", **kwargs
        )
        os.makedirs(vm.dir_path, exist_ok=True)
        return vm

    def close_app(self):
        self.app.close()
        del self.app
        for attr in ("template", "netvm1", "netvm2", "vm1", "vm2"):
            self.__dict__.pop(attr, None)

    def qdb_rm(self, path):
        for key in list(self.qdb):
            if key == path or (path.endswith("/") and key.startswith(path)):
                del self.qdb[key]

    @staticmethod
    def set_state(vm, state):
        # pylint: disable=protected-access
        vm._power_state = state

    def set_firewall(self, vm, action):
        vm.firewall.rules = [qubes.firewall.Rule(None, action=action)]
        vm.firewall.save()

    def firewall_entries(self, ip):
        return {
            key[len("/qubes-firewall/{}/".format(ip)) :]: value
            for key, value in self.qdb.items()
            if key.startswith("/qubes-firewall/{}/".format(ip))
        }

    def test_000_halted_duplicate_allowed(self):
        self.vm1.ip = "10.137.0.200"
        self.vm2.ip = self.vm1.ip
        self.vm2.ip = "10.137.0.201"
        # the source of a clone may be running, the new qube is halted
        self.set_state(self.vm1, "Running")
        self.vm2.ip = self.vm1.ip
        self.assertEqual(self.vm2.ip, self.vm1.ip)
        self.vm2.netvm = None
        self.vm2.netvm = self.netvm1
        self.netvm1.features["ipv6"] = "1"
        self.vm1.ip6 = "fd09:24ef:4179::a89:c8"
        self.vm2.ip6 = self.vm1.ip6

    def test_001_running_duplicate_rejected(self):
        self.vm1.ip = "10.137.0.200"
        auto_ip = self.vm2.ip
        self.set_state(self.vm1, "Running")
        self.set_state(self.vm2, "Running")
        with self.assertRaisesRegex(
            qubes.exc.QubesValueError, "already used by another running"
        ):
            self.vm2.ip = self.vm1.ip
        self.assertTrue(self.vm2.property_is_default("ip"))
        self.assertEqual(self.vm2.ip, auto_ip)
        # also while the other qube is starting
        self.set_state(self.vm1, "Transient")
        with self.assertRaises(qubes.exc.QubesValueError):
            self.vm2.ip = self.vm1.ip
        # a free address is fine
        self.vm2.ip = "10.137.0.202"
        # IPv6 the same way
        self.netvm1.features["ipv6"] = "1"
        with self.assertRaises(qubes.exc.QubesValueError):
            self.vm2.ip6 = self.vm1.ip6
        self.assertTrue(self.vm2.property_is_default("ip6"))
        # another NetVM is fine
        self.vm1.netvm = None
        self.set_state(self.vm1, "Halted")
        self.vm1.netvm = self.netvm2
        self.set_state(self.vm1, "Running")
        self.vm2.ip = "10.137.0.200"

    def test_002_running_netvm_change_rejected(self):
        self.vm1.ip = "10.137.0.200"
        self.vm2.netvm = self.netvm2
        self.vm2.ip = "10.137.0.200"
        self.set_state(self.vm1, "Running")
        self.set_state(self.vm2, "Running")
        with self.assertRaises(qubes.exc.QubesValueError):
            self.vm2.netvm = self.netvm1
        self.assertIs(self.vm2.netvm, self.netvm2)
        # reset to the default NetVM
        self.app.default_netvm = self.netvm1
        with self.assertRaises(qubes.exc.QubesValueError):
            del self.vm2.netvm
        self.assertIs(self.vm2.netvm, self.netvm2)
        # a halted qube may be moved, it cannot start then
        self.set_state(self.vm2, "Halted")
        self.vm2.netvm = self.netvm1
        with self.assertRaises(qubes.exc.QubesVMError):
            self.vm2.on_pre_spawn("domain-pre-spawn")

    def test_003_reset_to_automatic_address_in_use_rejected(self):
        auto_ip = self.vm1.ip
        self.vm1.ip = "10.137.0.200"
        self.vm2.ip = auto_ip
        self.set_state(self.vm1, "Running")
        self.set_state(self.vm2, "Running")
        with self.assertRaises(qubes.exc.QubesValueError):
            del self.vm1.ip
        self.assertEqual(str(self.vm1.ip), "10.137.0.200")
        self.set_state(self.vm1, "Halted")
        del self.vm1.ip
        self.assertEqual(self.vm1.ip, auto_ip)

    def test_004_start_refused_while_owner_runs(self):
        self.set_firewall(self.vm1, "drop")
        self.set_firewall(self.vm2, "accept")
        self.vm1.ip = "10.137.0.200"
        self.vm2.ip = "10.137.0.200"
        self.set_state(self.vm1, "Running")
        self.netvm1.reload_firewall_for_vm(self.vm1)
        self.assertEqual(
            self.firewall_entries("10.137.0.200")["0000"], "action=drop"
        )
        self.set_state(self.vm2, "Transient")
        with self.assertRaisesRegex(
            qubes.exc.QubesVMError, "already used by another running"
        ):
            self.vm2.on_pre_spawn("domain-pre-spawn")
        self.assertEqual(
            self.firewall_entries("10.137.0.200")["0000"], "action=drop"
        )
        # once the owner is halted, the other qube can start and its own
        # rules replace the old ones before its interface is created
        self.set_state(self.vm1, "Halted")
        self.vm2.on_pre_spawn("domain-pre-spawn")
        self.assertEqual(
            self.firewall_entries("10.137.0.200")["0000"], "action=accept"
        )
        self.assertEqual(self.vm2.get_power_state(), "Transient")

    def test_005_halted_duplicate_does_not_touch_owner_entries(self):
        self.set_firewall(self.vm1, "drop")
        self.set_firewall(self.vm2, "accept")
        self.vm1.ip = "10.137.0.200"
        self.vm1.features["net.fake-ip"] = "192.168.1.1"
        self.vm2.ip = "10.137.0.200"
        self.vm2.features["net.fake-ip"] = "192.168.1.2"
        self.set_state(self.vm1, "Running")
        self.netvm1.set_mapped_ip_info_for_vm(self.vm1)
        self.netvm1.reload_firewall_for_vm(self.vm1)
        before = dict(self.qdb)
        self.netvm1.set_mapped_ip_info_for_vm(self.vm2)
        self.netvm1.reload_firewall_for_vm(self.vm2)
        self.vm2.fire_event("firewall-changed")
        self.assertEqual(self.qdb, before)
        self.assertEqual(
            self.qdb["/mapped-ip/10.137.0.200/visible-ip"], "192.168.1.1"
        )

    def test_006_two_running_qubes_blocked_then_restored(self):
        # e.g. a duplicate from before this check existed
        self.set_firewall(self.vm1, "accept")
        self.set_firewall(self.vm2, "accept")
        self.vm1.ip = "10.137.0.200"
        self.vm2.ip = "10.137.0.200"
        self.set_state(self.vm1, "Running")
        self.set_state(self.vm2, "Running")
        self.netvm1.reload_firewall_for_vm(self.vm1)
        self.assertEqual(
            self.firewall_entries("10.137.0.200"), {"policy": "drop"}
        )
        self.netvm1.reload_firewall_for_vm(self.vm2)
        self.assertEqual(
            self.firewall_entries("10.137.0.200"), {"policy": "drop"}
        )
        self.set_state(self.vm2, "Halted")
        self.vm2.on_domain_shutdown_net("domain-shutdown")
        self.assertEqual(
            self.firewall_entries("10.137.0.200")["0000"], "action=accept"
        )

    def test_007_not_cloned_to_disposable(self):
        self.assertFalse(type(self.vm1).ip.clone)
        self.assertFalse(type(self.vm1).ip6.clone)
        self.vm1.ip = "10.137.0.200"
        self.vm1.ip6 = "fd09:24ef:4179::a89:c8"
        self.vm2.clone_properties(self.vm1)
        self.assertTrue(self.vm2.property_is_default("ip"))
        self.assertTrue(self.vm2.property_is_default("ip6"))

    def test_008_new_qube_avoids_static_address(self):
        qid = self.app.domains.get_new_unused_qid()
        self.vm1.ip = vmid_to_ipv4("10.137", qid)
        new = self.add_vm("test-new1", netvm=self.netvm1)
        self.assertNotEqual(new.qid, qid)
        self.assertNotEqual(new.ip, self.vm1.ip)
        qid = self.app.domains.get_new_unused_qid()
        self.vm2.ip6 = self.netvm1.get_ip6_for_vm(
            types.SimpleNamespace(qid=qid)
        )
        new = self.add_vm("test-new2", netvm=self.netvm1)
        self.assertNotEqual(new.qid, qid)
        # the same addresses as the NetVM gives
        dispvm = mock.Mock(spec=qubes.vm.dispvm.DispVM, dispid=42)
        self.assertEqual(
            qubes.vm.mix.net.automatic_addresses(42, disposable=True),
            {
                self.netvm1.get_ip_for_vm(dispvm),
                self.netvm1.get_ip6_for_vm(dispvm),
            },
        )
        self.assertEqual(
            qubes.vm.mix.net.automatic_addresses(new.qid),
            {new.ip, self.netvm1.get_ip6_for_vm(new)},
        )

    def test_009_new_disposable_avoids_static_address(self):
        self.vm1.ip = vmid_to_ipv4("10.138", 5)
        with patch("random.SystemRandom.randrange", side_effect=[5, 5, 6]):
            self.assertEqual(self.app.domains.get_new_unused_dispid(), 6)

    def test_010_default_netvm_change_checked(self):
        self.vm1.ip = "10.137.0.200"
        self.vm2.netvm = self.netvm2
        vm3 = self.add_vm("test-vm3")
        vm3.ip = "10.137.0.200"
        self.set_state(self.vm1, "Running")
        self.set_state(vm3, "Running")
        with self.assertRaises(qubes.exc.QubesValueError):
            self.app.default_netvm = self.netvm1
        self.assertIsNone(self.app.default_netvm)
        # two running qubes that both follow it
        vm4 = self.add_vm("test-vm4")
        vm4.ip = "10.137.0.201"
        vm3.ip = "10.137.0.201"
        self.set_state(vm4, "Running")
        with self.assertRaises(qubes.exc.QubesValueError):
            self.app.default_netvm = self.netvm1
        self.set_state(vm4, "Halted")
        self.app.default_netvm = self.netvm1
        self.assertIs(vm3.netvm, self.netvm1)

    def test_011_load_existing_duplicate(self):
        self.vm1.ip = "10.137.0.200"
        self.app.save()
        with open(self.store, encoding="utf-8") as fh:
            xml = fh.read()
        marker = '<property name="name">test-vm2</property>'
        xml = xml.replace(
            marker,
            marker + '<property name="ip">10.137.0.200</property>',
            1,
        )
        with open(self.store, "w", encoding="utf-8") as fh:
            fh.write(xml)
        self.close_app()
        self.app = qubes.Qubes(self.store, offline_mode=True, lock=False)
        self.assertEqual(
            self.app.domains["test-vm1"].ip, self.app.domains["test-vm2"].ip
        )

    def test_012_admin_api_clone_of_running_qube(self):
        # the calls qvm-clone makes for a property
        self.app.default_netvm = self.netvm1
        self.vm1.ip = "10.137.0.200"
        self.set_state(self.vm1, "Running")
        new = self.add_vm("test-clone")
        for prop, value in (
            ("ip", b"10.137.0.200"),
            ("netvm", b"test-net1"),
        ):
            api = qubes.api.admin.QubesAdminAPI(
                self.app,
                b"dom0",
                b"admin.vm.property.Set",
                b"test-clone",
                prop.encode(),
            )
            self.loop.run_until_complete(api.execute(untrusted_payload=value))
        self.assertEqual(new.ip, self.vm1.ip)
        self.assertIs(new.netvm, self.netvm1)
        with self.assertRaises(qubes.exc.QubesVMError):
            new.on_pre_spawn("domain-pre-spawn")

    def test_013_online_ip_change_protects_live_vif(self):
        self.netvm1.features["ipv6"] = "1"
        self.set_firewall(self.vm1, "drop")
        self.set_firewall(self.vm2, "accept")
        self.vm1.ip = "10.137.0.200"
        self.vm1.ip6 = "fd09:24ef:4179::a89:c8"
        self.vm2.ip = "10.137.0.200"
        self.set_state(self.vm1, "Running")
        with patch.object(self.vm1, "is_running", return_value=True):
            self.vm1.on_pre_spawn("domain-pre-spawn")
            # online IP change does not hot-reconfigure the live Xen VIF
            self.vm1.ip = "10.137.0.210"
            self.vm1.ip6 = "fd09:24ef:4179::a89:d2"
            # neither the live VIF address nor the pending address may be taken
            self.set_state(self.vm2, "Transient")
            with self.assertRaisesRegex(
                qubes.exc.QubesVMError, "already used by another running"
            ):
                self.vm2.on_pre_spawn("domain-pre-spawn")
            self.set_state(self.vm2, "Halted")
            vm3 = self.add_vm("test-vm3", netvm=self.netvm1)
            self.set_state(vm3, "Running")
            for busy_ip in ("10.137.0.200", "10.137.0.210"):
                with self.assertRaises(qubes.exc.QubesValueError):
                    vm3.ip = busy_ip
            with self.assertRaises(qubes.exc.QubesValueError):
                vm3.ip6 = "fd09:24ef:4179::a89:c8"
            self.set_state(vm3, "Halted")
            # live firewall updates and anti-spoofing follow the live VIF IP
            self.set_firewall(self.vm1, "accept")
            self.vm1.fire_event("firewall-changed")
            self.assertEqual(
                self.firewall_entries("10.137.0.200")["0000"], "action=accept"
            )
            self.assertEqual(
                self.firewall_entries("fd09:24ef:4179::a89:c8")["0000"],
                "action=accept",
            )
            self.netvm1.reload_connected_ips()
            self.assertIn("10.137.0.200", self.qdb["/connected-ips"].split())
            self.assertIn(
                "fd09:24ef:4179::a89:c8", self.qdb["/connected-ips6"].split()
            )
            # resetting ip to default still protects the live static VIF IP
            # from qid allocation until detach or shutdown
            live_qid_ip = vmid_to_ipv4("10.137", 200)
            self.vm1._active_net = (self.netvm1.qid, live_qid_ip, None)
            del self.vm1.ip
            self.assertIn(
                live_qid_ip, qubes.vm.mix.net.static_addresses(self.app.domains)
            )
            self.vm1._active_net = (
                self.netvm1.qid,
                ipaddress.IPv4Address("10.137.0.200"),
                ipaddress.IPv6Address("fd09:24ef:4179::a89:c8"),
            )
            # detaching the live VIF releases 10.137.0.200
            eth_xml = (
                '<domain><devices><interface type="ethernet">'
                '<ip address="10.137.0.200"/>'
                '<backenddomain name="test-net1"/>'
                "</interface></devices></domain>"
            )
            mock_dom = mock.Mock()
            mock_dom.XMLDesc.return_value = eth_xml
            with (
                patch.object(
                    qubes.vm.qubesvm.QubesVM,
                    "libvirt_domain",
                    new_callable=mock.PropertyMock,
                    return_value=mock_dom,
                ),
                patch.object(self.vm1, "is_paused", return_value=False),
            ):
                qubes.vm.mix.net.NetVMMixin.detach_network(self.vm1)
            mock_dom.detachDevice.assert_called_once()
        self.set_state(self.vm2, "Transient")
        self.vm2.on_pre_spawn("domain-pre-spawn")

    def test_014_paused_deferred_netvm_protects_both_netvms(self):
        self.set_firewall(self.vm1, "drop")
        self.vm1.ip = "10.137.0.200"
        self.vm2.ip = "10.137.0.200"
        vm3 = self.add_vm("test-vm3", netvm=self.netvm2)
        vm3.ip = "10.137.0.200"
        self.set_state(self.vm1, "Paused")
        with (
            patch.object(self.vm1, "is_running", return_value=True),
            patch.object(self.vm1, "is_paused", return_value=True),
        ):
            self.vm1.on_pre_spawn("domain-pre-spawn")
            self.vm1.netvm = self.netvm2
            self.assertEqual(
                self.vm1.features.get("deferred-netvm-original"), "test-net1"
            )
            # live VIF is still attached to netvm1, pending target is netvm2
            self.set_state(self.vm2, "Transient")
            with self.assertRaises(qubes.exc.QubesVMError):
                self.vm2.on_pre_spawn("domain-pre-spawn")
            self.set_state(self.vm2, "Halted")
            self.set_state(vm3, "Transient")
            with self.assertRaises(qubes.exc.QubesVMError):
                vm3.on_pre_spawn("domain-pre-spawn")
            self.set_state(vm3, "Halted")
            # QubesDB recreate on netvm1 still includes the deferred live VIF
            self.qdb.clear()
            self.netvm1.on_domain_qdb_create("domain-qdb-create")
            self.assertEqual(
                self.firewall_entries("10.137.0.200")["0000"], "action=drop"
            )
            self.set_firewall(self.vm1, "accept")
            self.vm1.fire_event("firewall-changed")
            self.assertEqual(
                self.firewall_entries("10.137.0.200")["0000"], "action=accept"
            )
            # shutting down netvm1 destroys the backend VIF and frees netvm1
            self.netvm1.on_domain_shutdown_net("domain-shutdown")
            self.assertIsNone(self.vm1._active_net)

    def test_015_domain_load_recovery_and_start_failed(self):
        self.vm1.ip = "10.137.0.210"
        self.vm2.ip = "10.137.0.200"
        self.set_state(self.vm1, "Running")
        eth_xml = (
            '<domain><devices><interface type="ethernet">'
            '<ip address=""/><ip address="bad-ip"/>'
            '<ip address="10.137.0.200"/>'
            '<ip address="fd09:24ef:4179::a89:c8" family="ipv6"/>'
            '<backenddomain name="test-net1"/>'
            "</interface></devices></domain>"
        )
        mock_dom = mock.Mock()
        mock_dom.XMLDesc.return_value = eth_xml
        with (
            patch.object(self.app.vmm, "_offline_mode", False),
            patch.object(self.vm1, "is_running", return_value=True),
            patch.object(
                qubes.vm.qubesvm.QubesVM,
                "libvirt_domain",
                new_callable=mock.PropertyMock,
                return_value=mock_dom,
            ),
        ):
            self.vm1.on_domain_load_netvm_loop_check("domain-load")
        self.assertEqual(
            self.vm1._active_net,
            (
                self.netvm1.qid,
                ipaddress.IPv4Address("10.137.0.200"),
                ipaddress.IPv6Address("fd09:24ef:4179::a89:c8"),
            ),
        )
        self.set_state(self.vm2, "Transient")
        with self.assertRaises(qubes.exc.QubesVMError):
            self.vm2.on_pre_spawn("domain-pre-spawn")
        # invalid XML or None libvirt_domain is ignored cleanly
        self.vm1._active_net = None
        bad_dom = mock.Mock()
        bad_dom.XMLDesc.return_value = "<broken"
        with (
            patch.object(self.app.vmm, "_offline_mode", False),
            patch.object(self.vm1, "is_running", return_value=True),
            patch.object(
                qubes.vm.qubesvm.QubesVM,
                "libvirt_domain",
                new_callable=mock.PropertyMock,
                return_value=bad_dom,
            ),
        ):
            self.vm1.on_domain_load_netvm_loop_check("domain-load")
        self.assertIsNone(self.vm1._active_net)
        with (
            patch.object(self.app.vmm, "_offline_mode", False),
            patch.object(self.vm1, "is_running", return_value=True),
            patch.object(
                qubes.vm.qubesvm.QubesVM,
                "libvirt_domain",
                new_callable=mock.PropertyMock,
                return_value=None,
            ),
        ):
            self.vm1.on_domain_load_netvm_loop_check("domain-load")
        self.assertIsNone(self.vm1._active_net)
        # domain-start-failed clears pre-spawn _active_net
        self.set_state(self.vm2, "Halted")
        self.vm1.ip = "10.137.0.200"
        self.vm1.on_pre_spawn("domain-pre-spawn")
        self.set_state(self.vm1, "Halted")
        self.vm1.on_domain_start_failed_net("domain-start-failed")
        self.assertIsNone(self.vm1._active_net)
        self.set_state(self.vm2, "Transient")
        self.vm2.on_pre_spawn("domain-pre-spawn")

    def test_016_ipv6_disabled_privacy_mapped_ip_and_attach(self):
        # 1. addresses_on skips automatic IPv6 when IPv6 is disabled on target
        self.vm2.netvm = self.netvm2
        self.vm1.ip6 = self.netvm1.get_ip6_for_vm(self.vm2)
        self.set_state(self.vm1, "Running")
        self.set_state(self.vm2, "Running")
        self.vm2.netvm = self.netvm1
        self.assertIs(self.vm2.netvm, self.netvm1)
        # also when IPv6 is enabled on netvm1, explicit empty ipv6 on vm2 wins
        self.vm2.netvm = self.netvm2
        self.netvm1.features["ipv6"] = "1"
        self.vm2.features["ipv6"] = ""
        self.vm2.netvm = self.netvm1
        self.assertIs(self.vm2.netvm, self.netvm1)
        # when ipv6 is actually enabled for vm2 on netvm1, conflict is rejected
        self.vm2.netvm = self.netvm2
        del self.vm2.features["ipv6"]
        with self.assertRaises(qubes.exc.QubesValueError):
            self.vm2.netvm = self.netvm1
        # 2. default_netvm conflict error does not leak either qube name
        vm3 = self.add_vm("test-secret-vm")
        self.vm1.ip = "10.137.0.200"
        vm3.ip = "10.137.0.200"
        self.set_state(vm3, "Running")
        with self.assertRaises(qubes.exc.QubesValueError) as ctx:
            self.app.default_netvm = self.netvm1
        self.assertNotIn("test-secret-vm", str(ctx.exception))
        self.assertNotIn("test-vm1", str(ctx.exception))
        self.set_state(vm3, "Halted")
        # 3. mapped-IP & firewall restored on shutdown AND on netvm detach
        self.set_firewall(self.vm1, "accept")
        self.set_firewall(self.vm2, "accept")
        self.vm1.features["net.fake-ip"] = "192.168.1.1"
        self.vm2.features["net.fake-ip"] = "192.168.1.2"
        self.set_state(self.vm2, "Halted")
        self.vm2.netvm = self.netvm1
        self.vm2.ip = "10.137.0.200"
        self.set_state(self.vm2, "Running")
        self.netvm1.set_mapped_ip_info_for_vm(self.vm2)
        self.netvm1.reload_firewall_for_vm(self.vm1)
        self.assertEqual(
            self.firewall_entries("10.137.0.200"), {"policy": "drop"}
        )
        mock_dom2 = mock.Mock()
        mock_dom2.XMLDesc.return_value = "<domain><devices/></domain>"
        with (
            patch.object(self.vm2, "is_running", return_value=True),
            patch.object(self.vm2, "is_paused", return_value=False),
            patch.object(
                qubes.vm.qubesvm.QubesVM,
                "libvirt_domain",
                new_callable=mock.PropertyMock,
                return_value=mock_dom2,
            ),
        ):
            self.vm2.netvm = None
        self.assertEqual(
            self.firewall_entries("10.137.0.200")["0000"], "action=accept"
        )
        self.assertEqual(
            self.qdb["/mapped-ip/10.137.0.200/visible-ip"], "192.168.1.1"
        )
        # 4. attach_network enforces conflict check and cleans up on error
        self.set_state(self.vm2, "Halted")
        self.vm2.netvm = self.netvm1
        self.set_state(self.vm2, "Running")
        with patch.object(self.vm2, "is_running", return_value=True):
            with self.assertRaises(qubes.exc.QubesValueError):
                qubes.vm.mix.net.NetVMMixin.attach_network(self.vm2)
        self.set_state(self.vm1, "Halted")
        self.vm1.on_domain_shutdown_net("domain-shutdown")
        mock_dom2.attachDevice.side_effect = RuntimeError("attach boom")
        mock_env = mock.Mock()
        mock_env.get_template.return_value.render.return_value = "<interface/>"
        with (
            patch.object(self.app, "env", mock_env),
            patch.object(self.vm2, "is_running", return_value=True),
            patch.object(self.vm2, "is_paused", return_value=False),
            patch.object(
                qubes.vm.qubesvm.QubesVM,
                "libvirt_domain",
                new_callable=mock.PropertyMock,
                return_value=mock_dom2,
            ),
        ):
            with self.assertRaises(RuntimeError):
                qubes.vm.mix.net.NetVMMixin.attach_network(self.vm2)
            self.assertIsNone(self.vm2._active_net)
            mock_dom2.attachDevice.side_effect = None
            qubes.vm.mix.net.NetVMMixin.attach_network(self.vm2)
            self.assertEqual(self.vm2._active_net[0], self.netvm1.qid)

            # cover remaining edge branches: explicit ip6 on addresses_on,
            # out-of-range automatic_addresses, missing qid, None eff_ip,
            # on_domain_shutdown_net with _active_net, and get_new_unused_qid
            # fallback when all free qids match a static address
            self.vm2.ip6 = "fd09:24ef:4179::a89:ee"
            self.assertEqual(
                qubes.vm.mix.net.addresses_on(self.vm2, self.netvm2)[1],
                ipaddress.IPv6Address("fd09:24ef:4179::a89:ee"),
            )
            self.assertTrue(qubes.vm.mix.net.automatic_addresses(0xFFFF))
            self.vm2._restore_shared_ip_owners(999, self.vm2.ip)
            self.vm2.on_domain_shutdown_net("domain-shutdown")
            self.set_state(self.vm2, "Halted")
            self.vm2.netvm = None
            del self.vm2.ip
            self.netvm1.set_mapped_ip_info_for_vm(self.vm2)
            free_qid = next(
                i
                for i in range(1, qubes.config.max_qid)
                if i not in set(self.app.domains.qids())
            )
            self.vm1.ip = vmid_to_ipv4("10.137", free_qid)
            with patch("qubes.config.max_qid", free_qid + 1):
                self.assertEqual(
                    self.app.domains.get_new_unused_qid(), free_qid
                )
