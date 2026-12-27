# pylint: disable=protected-access,pointless-statement

#
# The Qubes OS Project, https://www.qubes-os.org/
#
# Copyright (C) 2014-2015  Joanna Rutkowska <joanna@invisiblethingslab.com>
# Copyright (C) 2014-2015  Wojtek Porczyk <woju@invisiblethingslab.com>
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
import tempfile
from unittest import mock

import lxml.etree

import qubes
import qubes.events

import qubes.tests
import qubes.tests.init
import qubes.tests.storage_reflink

import logging
import time

from qubes.tests.vm.qubesvm import TestQubesDB


class TestApp(qubes.tests.TestEmitter):

    def __init__(self):
        super().__init__()
        self.log = mock.Mock()


class TC_20_QubesHost(qubes.tests.QubesTestCase):
    def setUp(self):
        super().setUp()
        self.app = TestApp()
        self.app.vmm = mock.Mock()
        self.qubes_host = qubes.app.QubesHost(self.app)
        self.maxDiff = None

        self.libvirt_info = ["x86_64", 32404, 16, 2995, 1, 1, 16, 1]
        self.xen_physinfo = {
            "nr_nodes": 1,
            "threads_per_core": 1,
            "cores_per_socket": 16,
            "nr_cpus": 16,
            "total_memory": 33182508,
            "free_memory": 23905768,
            "scrub_memory": 0,
            "cpu_khz": 2995195,
            "hw_caps": "...",
            "virt_caps": "hvm pv hvm_directio pv_directio",
        }
        self.app.vmm.configure_mock(
            **{
                "libvirt_conn.getInfo.return_value": self.libvirt_info,
                "xc.physinfo.return_value": self.xen_physinfo,
            }
        )

    def test_010_iommu_supported(self):
        physinfo = self.xen_physinfo
        physinfo["virt_caps"] = "hvm hvm_directio"
        self.app.vmm.configure_mock(**{"xc.physinfo.return_value": physinfo})
        self.assertEqual(self.qubes_host.is_iommu_supported(), True)

    def test_011_iommu_supported(self):
        physinfo = self.xen_physinfo
        physinfo["virt_caps"] = "hvm hvm_directio pv pv_directio"
        self.app.vmm.configure_mock(**{"xc.physinfo.return_value": physinfo})
        self.assertEqual(self.qubes_host.is_iommu_supported(), True)

    def test_012_iommu_supported(self):
        physinfo = self.xen_physinfo
        physinfo["virt_caps"] = "hvm pv"
        self.app.vmm.configure_mock(**{"xc.physinfo.return_value": physinfo})
        self.assertEqual(self.qubes_host.is_iommu_supported(), False)

    def test_030_attrs(self):
        self.app.vmm.offline_mode = False
        self.qubes_host = qubes.app.QubesHost(self.app)
        self.assertEqual(
            self.qubes_host.memory_total, self.xen_physinfo["total_memory"]
        )
        self.assertEqual(self.qubes_host.no_cpus, self.libvirt_info[2])

        self.app.vmm.is_xen = False
        self.app.vmm.offline_mode = False
        self.qubes_host = qubes.app.QubesHost(self.app)
        self.assertEqual(
            self.qubes_host.memory_total, self.libvirt_info[1] * 1024
        )

    def test_040_cpu_family_model_cached(self):
        """The cached CPU model stays the model after host info is fetched."""
        self.app.vmm.offline_mode = False
        cpuinfo = "processor\t: 0\ncpu family\t: 6\nmodel\t\t: 58\n\n"
        with mock.patch(
            "builtins.open", mock.mock_open(read_data=cpuinfo)
        ) as mock_open:
            self.assertEqual(self.qubes_host.cpu_family_model, (6, 58))
            self.assertEqual(self.qubes_host.no_cpus, self.libvirt_info[2])
            self.assertEqual(self.qubes_host.cpu_family_model, (6, 58))
        mock_open.assert_called_once()


class TC_30_VMCollection(qubes.tests.QubesTestCase):
    def setUp(self):
        super().setUp()
        self.app = TestApp()
        self.vms = qubes.app.VMCollection(self.app)
        self.app.log = logging.getLogger()

        self.testvm1 = qubes.tests.init.TestVM(
            None, None, qid=1, name="testvm1"
        )
        self.testvm2 = qubes.tests.init.TestVM(
            None, None, qid=2, name="testvm2"
        )

        self.addCleanup(self.cleanup_vmcollection)

    def cleanup_vmcollection(self):
        self.testvm1.close()
        self.testvm2.close()
        self.vms.close()
        del self.testvm1
        del self.testvm2
        del self.vms
        del self.app

    def test_000_contains(self):
        self.vms._dict = {1: self.testvm1}

        self.assertIn(1, self.vms)
        self.assertIn("testvm1", self.vms)
        self.assertIn(self.testvm1, self.vms)

        self.assertNotIn(2, self.vms)
        self.assertNotIn("testvm2", self.vms)
        self.assertNotIn(self.testvm2, self.vms)

    def test_001_getitem(self):
        self.vms._dict = {1: self.testvm1}

        self.assertIs(self.vms[1], self.testvm1)
        self.assertIs(self.vms["testvm1"], self.testvm1)
        self.assertIs(self.vms[self.testvm1], self.testvm1)

    def test_002_add(self):
        self.vms.add(self.testvm1)
        self.assertIn(1, self.vms)

        self.assertEventFired(
            self.app, "domain-add", kwargs={"vm": self.testvm1}
        )

        with self.assertRaises(TypeError):
            self.vms.add(object())

        testvm_qid_collision = qubes.tests.init.TestVM(
            None, None, name="testvm2", qid=1
        )
        testvm_name_collision = qubes.tests.init.TestVM(
            None, None, name="testvm1", qid=2
        )

        with self.assertRaises(ValueError):
            self.vms.add(testvm_qid_collision)
        with self.assertRaises(ValueError):
            self.vms.add(testvm_name_collision)

    def test_003_qids(self):
        self.vms.add(self.testvm1)
        self.vms.add(self.testvm2)

        self.assertCountEqual(self.vms.qids(), [1, 2])
        self.assertCountEqual(self.vms.keys(), [1, 2])

    def test_004_names(self):
        self.vms.add(self.testvm1)
        self.vms.add(self.testvm2)

        self.assertCountEqual(self.vms.names(), ["testvm1", "testvm2"])

    def test_005_vms(self):
        self.vms.add(self.testvm1)
        self.vms.add(self.testvm2)

        self.assertCountEqual(self.vms.vms(), [self.testvm1, self.testvm2])
        self.assertCountEqual(self.vms.values(), [self.testvm1, self.testvm2])

    def test_006_items(self):
        self.vms.add(self.testvm1)
        self.vms.add(self.testvm2)

        self.assertCountEqual(
            self.vms.items(), [(1, self.testvm1), (2, self.testvm2)]
        )

    def test_007_len(self):
        self.vms.add(self.testvm1)
        self.vms.add(self.testvm2)

        self.assertEqual(len(self.vms), 2)

    def test_008_delitem(self):
        self.vms.add(self.testvm1)
        self.vms.add(self.testvm2)

        del self.vms["testvm2"]

        self.assertCountEqual(self.vms.vms(), [self.testvm1])
        self.assertEventFired(
            self.app, "domain-delete", kwargs={"vm": self.testvm2}
        )

    def test_100_get_new_unused_qid(self):
        self.vms.add(self.testvm1)
        self.vms.add(self.testvm2)

        self.vms.get_new_unused_qid()

    def test_999999_get_new_unused_dispid(self):
        with mock.patch("random.SystemRandom") as random:
            random.return_value.randrange.side_effect = [11, 22, 33, 44, 55, 66]
            # Testing overal functionality
            self.assertEqual(self.vms.get_new_unused_dispid(), 11)
            self.assertEqual(self.vms.get_new_unused_dispid(), 22)
            self.assertEqual(self.vms.get_new_unused_dispid(), 33)
            # Testing no reuse
            self.vms._recent_dispids[44] = time.monotonic()
            self.assertNotEqual(self.vms.get_new_unused_dispid(), 44)
            # Testing reuse after safe period
            self.vms._recent_dispids[66] = (
                time.monotonic() - self.vms._no_dispid_reuse_period - 1
            )
            self.assertEqual(self.vms.get_new_unused_dispid(), 66)
            self.assertFalse(66 in self.vms._recent_dispids)


#   def test_200_get_vms_based_on(self):
#       pass

#   def test_201_get_vms_connected_to(self):
#       pass


class TC_80_QubesInitialPools(qubes.tests.QubesTestCase):
    def setUp(self):
        super().setUp()
        self.app = qubes.Qubes(
            "/tmp/qubestest.xml", load=False, offline_mode=True
        )
        self.test_dir = "/var/tmp/test-varlibqubes"
        self.test_patch = mock.patch.dict(
            qubes.config.defaults["pool_configs"]["varlibqubes"],
            {"dir_path": self.test_dir},
        )
        self.test_patch.start()

    def tearDown(self):
        self.test_patch.stop()
        self.app.close()
        del self.app

    def get_driver(self, fs_type, accessible):
        qubes.tests.storage_reflink.mkdir_fs(
            self.test_dir,
            fs_type,
            accessible=accessible,
            cleanup_via=self.addCleanup,
        )
        self.app.load_initial_values()

        varlibqubes = self.app.pools["varlibqubes"]
        self.assertEqual(varlibqubes.dir_path, self.test_dir)
        return varlibqubes.driver

    def test_100_varlibqubes_btrfs_accessible(self):
        self.assertEqual(self.get_driver("btrfs", True), "file-reflink")

    def test_101_varlibqubes_btrfs_inaccessible(self):
        self.assertEqual(self.get_driver("btrfs", False), "file")

    def test_102_varlibqubes_ext4_accessible(self):
        self.assertEqual(self.get_driver("ext4", True), "file")

    def test_103_varlibqubes_ext4_inaccessible(self):
        self.assertEqual(self.get_driver("ext4", False), "file")


class TC_89_QubesEmpty(qubes.tests.QubesTestCase):
    def tearDown(self):
        try:
            os.unlink("/tmp/qubestest.xml")
        except:  # pylint: disable=bare-except
            pass
        try:
            self.app.close()
            del self.app
        except AttributeError:
            pass
        super().tearDown()

    @qubes.tests.skipUnlessDom0
    def test_000_init_empty(self):
        # pylint: disable=unused-variable,bare-except
        try:
            os.unlink("/tmp/qubestest.xml")
        except FileNotFoundError:
            pass
        qubes.Qubes.create_empty_store("/tmp/qubestest.xml").close()

    def test_101_property_migrate_disposable_template(self):
        xml_template = """<?xml version="1.0" encoding="utf-8" ?>
        <qubes version="3.0">
            <properties>
                <property name="default_template"></property>
                <property name="default_dispvm">{app_default_dispvm}</property>
                <property name="management_dispvm">{app_management_dispvm}</property>
            </properties>
            <labels>
                <label id="label-1" color="#cc0000">red</label>
            </labels>
            <pools>
              <pool driver="file" dir_path="/tmp/qubes-test" name="default"/>
            </pools>
            <domains>

                <domain class="AdminVM" id="domain-0">
                    <properties>
                        <property name="default_dispvm">{adminvm_default_dispvm}</property>
                    </properties>
                </domain>

                <domain class="StandaloneVM" id="domain-1">
                    <properties>
                        <property name="qid">1</property>
                        <property name="name">work</property>
                        <property name="label" ref="label-1" />
                        <property name="uuid">2fcfc1f4-b2fe-4361-931a-c5294b35edfa</property>
                        <property name="management_dispvm">{work_management_dispvm}</property>
                    </properties>
                    <features/>
                    <devices class="pci"/>
                </domain>

                <domain class="StandaloneVM" id="domain-2">
                    <properties>
                        <property name="qid">3</property>
                        <property name="name">disp-template</property>
                        <property name="label" ref="label-1" />
                        <property name="uuid">2ccfc1f4-b2fe-4361-931a-c5294b35edfa</property>
                        <property name="template_for_dispvms">True</property>
                    </properties>
                </domain>

            </domains>
        </qubes>
        """

        with self.subTest("default"):
            with open("/tmp/qubestest.xml", "w", encoding="ascii") as xml_file:
                xml_file.write(
                    xml_template.format(
                        app_default_dispvm="disp-template",
                        app_management_dispvm="disp-template",
                        adminvm_default_dispvm="disp-template",
                        work_management_dispvm="disp-template",
                    )
                )
            app = qubes.Qubes("/tmp/qubestest.xml", offline_mode=True)
            adminvm = app.domains["dom0"]
            work = app.domains["work"]
            disp_template = app.domains["disp-template"]

            self.assertFalse(app.property_is_default("default_dispvm"))
            self.assertEqual(app.default_dispvm, disp_template)
            self.assertFalse(app.property_is_default("management_dispvm"))
            self.assertEqual(app.management_dispvm, disp_template)

            self.assertFalse(adminvm.property_is_default("default_dispvm"))
            self.assertEqual(adminvm.default_dispvm, disp_template)

            self.assertTrue(work.property_is_default("default_dispvm"))
            self.assertEqual(work.default_dispvm, disp_template)
            self.assertFalse(work.property_is_default("management_dispvm"))
            self.assertEqual(work.management_dispvm, disp_template)

            self.assertTrue(disp_template.property_is_default("default_dispvm"))
            self.assertEqual(disp_template.default_dispvm, disp_template)
            self.assertTrue(
                disp_template.property_is_default("management_dispvm")
            )
            self.assertEqual(disp_template.management_dispvm, disp_template)

            app.close()
            del app

        with self.subTest("invalid-system"):
            with open("/tmp/qubestest.xml", "w", encoding="ascii") as xml_file:
                xml_file.write(
                    xml_template.format(
                        app_default_dispvm="work",
                        app_management_dispvm="work",
                        adminvm_default_dispvm="disp-template",
                        work_management_dispvm="disp-template",
                    )
                )
            app = qubes.Qubes("/tmp/qubestest.xml", offline_mode=True)
            adminvm = app.domains["dom0"]
            work = app.domains["work"]
            disp_template = app.domains["disp-template"]

            self.assertFalse(app.property_is_default("default_dispvm"))
            self.assertEqual(app.default_dispvm, None)
            self.assertFalse(app.property_is_default("management_dispvm"))
            self.assertEqual(app.management_dispvm, None)

            self.assertFalse(adminvm.property_is_default("default_dispvm"))
            self.assertEqual(adminvm.default_dispvm, disp_template)

            self.assertTrue(work.property_is_default("default_dispvm"))
            self.assertEqual(work.default_dispvm, None)
            self.assertFalse(work.property_is_default("management_dispvm"))
            self.assertEqual(work.management_dispvm, disp_template)

            self.assertTrue(disp_template.property_is_default("default_dispvm"))
            self.assertEqual(disp_template.default_dispvm, None)
            self.assertTrue(
                disp_template.property_is_default("management_dispvm")
            )
            self.assertEqual(disp_template.management_dispvm, None)

            app.close()
            del app

        with self.subTest("invalid-per-qube"):
            with open("/tmp/qubestest.xml", "w", encoding="ascii") as xml_file:
                xml_file.write(
                    xml_template.format(
                        app_default_dispvm="disp-template",
                        app_management_dispvm="disp-template",
                        adminvm_default_dispvm="work",
                        work_management_dispvm="work",
                    )
                )
            app = qubes.Qubes("/tmp/qubestest.xml", offline_mode=True)
            adminvm = app.domains["dom0"]
            work = app.domains["work"]
            disp_template = app.domains["disp-template"]

            self.assertFalse(app.property_is_default("default_dispvm"))
            self.assertEqual(app.default_dispvm, disp_template)
            self.assertFalse(app.property_is_default("management_dispvm"))
            self.assertEqual(app.management_dispvm, disp_template)

            self.assertFalse(adminvm.property_is_default("default_dispvm"))
            self.assertEqual(adminvm.default_dispvm, None)

            self.assertTrue(work.property_is_default("default_dispvm"))
            self.assertEqual(work.default_dispvm, disp_template)
            self.assertFalse(work.property_is_default("management_dispvm"))
            self.assertEqual(work.management_dispvm, None)

            self.assertTrue(disp_template.property_is_default("default_dispvm"))
            self.assertEqual(disp_template.default_dispvm, disp_template)
            self.assertTrue(
                disp_template.property_is_default("management_dispvm")
            )
            self.assertEqual(disp_template.management_dispvm, disp_template)

            app.close()
            del app

    def test_102_property_migrate_label(self):
        xml_template = """<?xml version="1.0" encoding="utf-8" ?>
        <qubes version="3.0">
            <labels>
                <label id="label-1" color="{old_gray}">gray</label>
            </labels>
            <pools>
              <pool driver="file" dir_path="/tmp/qubes-test" name="default"/>
            </pools>
            <domains>
                <domain class="StandaloneVM" id="domain-1">
                    <properties>
                        <property name="qid">1</property>
                        <property name="name">sys-net</property>
                        <property name="provides_network">True</property>
                        <property name="label" ref="label-1" />
                        <property name="netvm"></property>
                        <property name="uuid">2fcfc1f4-b2fe-4361-931a-c5294b35edfa</property>
                    </properties>
                    <features/>
                    <devices class="pci"/>
                </domain>
            </domains>
        </qubes>
        """
        with self.subTest("replace_label"):
            with open("/tmp/qubestest.xml", "w", encoding="ascii") as xml_file:
                xml_file.write(xml_template.format(old_gray="0x555753"))
            app = qubes.Qubes("/tmp/qubestest.xml", offline_mode=True)
            self.assertEqual(app.get_label("gray").color, "0x555555")
            app.close()
            del app

        with self.subTest("dont_replace_label"):
            with open("/tmp/qubestest.xml", "w", encoding="ascii") as xml_file:
                xml_file.write(xml_template.format(old_gray="0x123456"))
            app = qubes.Qubes("/tmp/qubestest.xml", offline_mode=True)
            self.assertEqual(app.get_label("gray").color, "0x123456")
            app.close()
            del app

    def test_200_load_pools(self):
        qubes_xml = """<?xml version="1.0" encoding="utf-8" ?>
        <qubes version="3.0">
            <labels>
                <label id="label-1" color="{old_gray}">gray</label>
            </labels>
            <pools>
              <pool driver="file" dir_path="/tmp/qubes-test" name="default" ephemeral_volatile="False"/>
            </pools>
            <domains>
            </domains>
        </qubes>
        """
        with open("/tmp/qubestest.xml", "w", encoding="ascii") as xml_file:
            xml_file.write(qubes_xml)
        app = qubes.Qubes("/tmp/qubestest.xml", offline_mode=True)
        self.assertEqual(app.pools["default"].ephemeral_volatile, False)
        self.assertEqual(app.pools["default"].dir_path, "/tmp/qubes-test")
        app.close()
        del app


class TC_90_Qubes(qubes.tests.QubesTestCase):
    sample_xc_domain_getinfo = [
        {
            "paused": 0,
            "cpu_time": 243951379111104,
            "ssidref": 0,
            "hvm": 0,
            "shutdown_reason": 255,
            "dying": 0,
            "mem_kb": 3733212,
            "domid": 0,
            "max_vcpu_id": 7,
            "crashed": 0,
            "running": 1,
            "maxmem_kb": 3734236,
            "shutdown": 0,
            "online_vcpus": 8,
            "handle": [0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0],
            "cpupool": 0,
            "blocked": 0,
        },
        {
            "paused": 0,
            "cpu_time": 2849496569205,
            "ssidref": 0,
            "hvm": 0,
            "shutdown_reason": 255,
            "dying": 0,
            "mem_kb": 303916,
            "domid": 1,
            "max_vcpu_id": 0,
            "crashed": 0,
            "running": 0,
            "maxmem_kb": 308224,
            "shutdown": 0,
            "online_vcpus": 1,
            "handle": [
                116,
                174,
                229,
                207,
                17,
                1,
                79,
                39,
                191,
                37,
                41,
                186,
                205,
                158,
                219,
                8,
            ],
            "cpupool": 0,
            "blocked": 1,
        },
        {
            "paused": 0,
            "cpu_time": 249658663079978,
            "ssidref": 0,
            "hvm": 0,
            "shutdown_reason": 255,
            "dying": 0,
            "mem_kb": 3782668,
            "domid": 2,
            "max_vcpu_id": 7,
            "crashed": 0,
            "running": 0,
            "maxmem_kb": 3783692,
            "shutdown": 0,
            "online_vcpus": 8,
            "handle": [
                169,
                95,
                55,
                127,
                140,
                94,
                79,
                220,
                186,
                210,
                117,
                5,
                148,
                11,
                185,
                206,
            ],
            "cpupool": 0,
            "blocked": 1,
        },
    ]

    def setUp(self):
        super().setUp()
        self.app = qubes.Qubes(
            "/tmp/qubestest.xml", load=False, offline_mode=True
        )
        self.app.default_kernel = "dummy"
        self.addCleanup(self.cleanup_qubes)
        patcher = mock.patch(
            "qubes.config.qmemman_avail_mem_file",
            "/nonexistent/qmemman-avail-mem",
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.app.load_initial_values()
        self.template = self.app.add_new_vm(
            "TemplateVM", name="test-template", label="green"
        )
        self.template.features["qrexec"] = True
        self.template.features["supported-rpc.qubes.WaitForRunningSystem"] = (
            True
        )
        self.template.features["supported-rpc.qubes.WaitForSession"] = True
        self.appvm = self.app.add_new_vm(
            "AppVM",
            name="test-dvm",
            template=self.template,
            label="red",
        )
        self.appvm_alt = self.app.add_new_vm(
            qubes.vm.appvm.AppVM,
            name="test-alt-dvm",
            template=self.template,
            label="red",
        )
        for qube in [self.appvm, self.appvm_alt]:
            qube.features["gui"] = False
            qube.template_for_dispvms = True
        self.app.save()
        self.emitter = qubes.tests.TestEmitter()
        self.maxDiff = None

    def tearDown(self):
        try:
            os.unlink("/tmp/qubestest.xml")
        except:  # pylint: disable=bare-except
            pass
        del self.emitter
        super().tearDown()

    def cleanup_qubes(self):
        self.app.close()
        del self.app
        try:
            del self.template
            del self.appvm
            del self.appvm_alt
        except AttributeError:
            pass

    @mock.patch("qubes.vm.adminvm.AdminVM.untrusted_qdb")
    @mock.patch("qubes.vm.qubesvm.QubesVM.untrusted_qdb")
    def test_000_get_vm_stats_single(self, mock_qubesdb, mock_adminvm_qubesdb):
        names = {
            0: "Domain-0",
            1: self.app.domains[1].name,
            2: self.app.domains[2].name,
        }
        xenstore = {
            "/local/domain/0/memory/meminfo": b"849924",
            "/local/domain/1/memory/meminfo": b"849925",
            "/local/domain/2/memory/meminfo": b"849926",
            "/local/domain/0/memory/swapinfo": None,
            "/local/domain/1/memory/swapinfo": b"35",
            "/local/domain/2/memory/swapinfo": b"4",
        }

        qdb = {"/qubes-service/meminfo-writer": "1"}
        test_qubesdb = TestQubesDB(data=qdb)
        for obj in [mock_qubesdb, mock_adminvm_qubesdb]:
            obj.write.side_effect = test_qubesdb.write
            obj.rm.side_effect = test_qubesdb.rm
            obj.read.side_effect = test_qubesdb.read

        self.app.get_name_from_domid = lambda domid: names[domid]
        self.app.vmm = mock.Mock()
        self.app.vmm.configure_mock(
            **{
                "xc.domain_getinfo.return_value": self.sample_xc_domain_getinfo,
                "is_xen.return_value": True,
                "xs.read.side_effect": lambda _, path: xenstore[path],
            }
        )

        info_time, info = self.app.host.get_vm_stats()

        self.assertEqual(
            self.app.vmm.mock_calls,
            [
                ("xc.domain_getinfo", (0, 1024)),
                ("xs.read", ("", "/local/domain/0/memory/meminfo")),
                ("xs.read", ("", "/local/domain/0/memory/swapinfo")),
                ("xs.read", ("", "/local/domain/1/memory/meminfo")),
                ("xs.read", ("", "/local/domain/1/memory/swapinfo")),
                ("xs.read", ("", "/local/domain/2/memory/meminfo")),
                ("xs.read", ("", "/local/domain/2/memory/swapinfo")),
            ],
        )
        self.assertIsNotNone(info_time)
        expected_info = {
            0: {
                "name": "dom0",
                "is_stubdom": False,
                "memory_assigned_total": 3734236,
                "memory_assigned_usable": 3733212,
                "memory_kb": 3733212,
                "memory_with_swap_used": 849924,
                "cpu_time": 243951379111104,
                "cpu_usage": 0,
                "cpu_usage_raw": 0,
                "online_vcpus": 8,
                "stubdom_xid": -1,
                "xs_meminfo": True,
                "xs_swapinfo": False,
            },
            1: {
                "name": names[1],
                "is_stubdom": False,
                "memory_assigned_total": 308224,
                "memory_assigned_usable": 303916,
                "memory_kb": 303916,
                "memory_with_swap_used": 849925,
                "swap_used": 35,
                "cpu_time": 2849496569205,
                "cpu_usage": 0,
                "cpu_usage_raw": 0,
                "online_vcpus": 1,
                "stubdom_xid": -1,
                "xs_meminfo": True,
                "xs_swapinfo": True,
            },
            2: {
                "name": names[2],
                "is_stubdom": False,
                "memory_assigned_total": 3783692,
                "memory_assigned_usable": 3782668,
                "memory_kb": 3782668,
                "memory_with_swap_used": 849926,
                "swap_used": 4,
                "cpu_time": 249658663079978,
                "cpu_usage": 0,
                "cpu_usage_raw": 0,
                "online_vcpus": 8,
                "stubdom_xid": -1,
                "xs_meminfo": True,
                "xs_swapinfo": True,
            },
        }
        self.assertEqual(info, expected_info)

    @mock.patch("qubes.vm.adminvm.AdminVM.untrusted_qdb")
    @mock.patch("qubes.vm.qubesvm.QubesVM.untrusted_qdb")
    def test_001_get_vm_stats_twice(self, mock_qubesdb, mock_adminvm_qubesdb):
        names = {
            0: "Domain-0",
            1: self.app.domains[1].name,
            2: self.app.domains[2].name,
        }

        xenstore = {
            "/local/domain/0/memory/meminfo": b"849924",
            "/local/domain/1/memory/meminfo": b"849925",
            "/local/domain/2/memory/meminfo": b"849926",
            "/local/domain/0/memory/swapinfo": b"0",
            "/local/domain/1/memory/swapinfo": None,
            "/local/domain/2/memory/swapinfo": b"4",
        }
        self.app.get_name_from_domid = lambda domid: names[domid]
        self.app.vmm = mock.Mock()
        self.app.vmm.configure_mock(
            **{
                "xc.domain_getinfo.return_value": self.sample_xc_domain_getinfo,
                "is_xen.return_value": True,
                "xs.read.side_effect": lambda _, path: xenstore[path],
            }
        )
        self.maxDiff = None
        self.app.stats_interval = 1

        qdb = {"/qubes-service/meminfo-writer": "1"}
        test_qubesdb = TestQubesDB(data=qdb)
        for obj in [mock_qubesdb, mock_adminvm_qubesdb]:
            obj.write.side_effect = test_qubesdb.write
            obj.rm.side_effect = test_qubesdb.rm
            obj.read.side_effect = test_qubesdb.read

        prev_time, prev_info = self.app.host.get_vm_stats()
        self.assertIsNotNone(prev_time)

        # Test using data from cache.
        time.sleep(self.app.stats_interval / 2)
        new_time, new_info = self.app.host.get_vm_stats()
        self.assertEqual(prev_time, new_time)
        self.assertEqual(prev_info, new_info)

        # Test cache expired.
        self.app.host._stats_cache_data[0]["cpu_time"] -= (
            8 * 10**8
        )  # 0.8s X interval
        self.app.host._stats_cache_data[1]["cpu_time"] -= 10**9  # 1s X interval
        self.app.host._stats_cache_data[2]["cpu_time"] -= 10**9  # 1s X interval

        time.sleep(self.app.stats_interval / 2)
        info_time, info = self.app.host.get_vm_stats()
        self.assertNotEqual(new_time, info_time)

        expected_info = {
            0: {
                "name": "dom0",
                "is_stubdom": False,
                "memory_assigned_total": 3734236,
                "memory_assigned_usable": 3733212,
                "memory_kb": 3733212,
                "memory_with_swap_used": 849924,
                "swap_used": 0,
                "cpu_time": 243951379111104,
                "cpu_usage": 10,
                "cpu_usage_raw": 80,
                "online_vcpus": 8,
                "stubdom_xid": -1,
                "xs_meminfo": True,
                "xs_swapinfo": True,
            },
            1: {
                "name": names[1],
                "is_stubdom": False,
                "memory_assigned_total": 308224,
                "memory_assigned_usable": 303916,
                "memory_kb": 303916,
                "memory_with_swap_used": 849925,
                "cpu_time": 2849496569205,
                "cpu_usage": 100,
                "cpu_usage_raw": 100,
                "online_vcpus": 1,
                "stubdom_xid": -1,
                "xs_meminfo": True,
                "xs_swapinfo": False,
            },
            2: {
                "name": names[2],
                "is_stubdom": False,
                "memory_assigned_total": 3783692,
                "memory_assigned_usable": 3782668,
                "memory_kb": 3782668,
                "memory_with_swap_used": 849926,
                "swap_used": 4,
                "cpu_time": 249658663079978,
                "cpu_usage": 12,
                "cpu_usage_raw": 100,
                "online_vcpus": 8,
                "stubdom_xid": -1,
                "xs_meminfo": True,
                "xs_swapinfo": True,
            },
        }
        self.assertEqual(info, expected_info)

        self.assertEqual(
            self.app.vmm.mock_calls,
            [
                ("xc.domain_getinfo", (0, 1024), {}),
                ("xs.read", ("", "/local/domain/0/memory/meminfo")),
                ("xs.read", ("", "/local/domain/0/memory/swapinfo")),
                ("xs.read", ("", "/local/domain/1/memory/meminfo")),
                ("xs.read", ("", "/local/domain/1/memory/swapinfo")),
                ("xs.read", ("", "/local/domain/2/memory/meminfo")),
                ("xs.read", ("", "/local/domain/2/memory/swapinfo")),
                ("xc.domain_getinfo", (0, 1024), {}),
                ("xs.read", ("", "/local/domain/0/memory/meminfo")),
                ("xs.read", ("", "/local/domain/0/memory/swapinfo")),
                ("xs.read", ("", "/local/domain/1/memory/meminfo")),
                ("xs.read", ("", "/local/domain/2/memory/meminfo")),
                ("xs.read", ("", "/local/domain/2/memory/swapinfo")),
            ],
        )

    def test_002_get_vm_stats_one_vm(self):
        names = {
            0: "Domain-0",
            1: self.app.domains[1].name,
            2: self.app.domains[2].name,
        }
        xenstore = {
            "/local/domain/0/memory/meminfo": b"849924",
            "/local/domain/1/memory/meminfo": b"849925",
            "/local/domain/2/memory/meminfo": b"849926",
            "/local/domain/0/memory/swapinfo": b"0",
            "/local/domain/1/memory/swapinfo": None,
            "/local/domain/2/memory/swapinfo": b"4",
        }
        self.app.get_name_from_domid = lambda domid: names[domid]
        self.app.vmm = mock.Mock()
        self.app.vmm.configure_mock(
            **{
                "xc.domain_getinfo.return_value": self.sample_xc_domain_getinfo,
                "is_xen.return_value": True,
                "xs.read.side_effect": lambda _, path: xenstore[path],
            }
        )

        info_time, _info = self.app.host.get_vm_stats()
        self.assertIsNotNone(info_time)

        self.assertEqual(
            self.app.vmm.mock_calls,
            [
                ("xc.domain_getinfo", (0, 1024), {}),
                ("xs.read", ("", "/local/domain/0/memory/meminfo")),
                ("xs.read", ("", "/local/domain/0/memory/swapinfo")),
                ("xs.read", ("", "/local/domain/1/memory/meminfo")),
                ("xs.read", ("", "/local/domain/1/memory/swapinfo")),
                ("xs.read", ("", "/local/domain/2/memory/meminfo")),
                ("xs.read", ("", "/local/domain/2/memory/swapinfo")),
            ],
        )

    def test_003_get_vm_stats_memory_available(self):
        """memory_available is read from qmemman's file, only for dom0"""
        names = {
            0: "Domain-0",
            1: self.app.domains[1].name,
            2: self.app.domains[2].name,
        }
        self.app.get_name_from_domid = lambda domid: names[domid]
        self.app.vmm = mock.Mock()
        self.app.vmm.configure_mock(
            **{
                "xc.domain_getinfo.return_value": self.sample_xc_domain_getinfo,
                "is_xen.return_value": True,
                "xs.read.return_value": None,
            }
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            avail_file = os.path.join(tmpdir, "qmemman-avail-mem")
            with mock.patch("qubes.config.qmemman_avail_mem_file", avail_file):
                _, info = self.app.host.get_vm_stats()
                self.assertNotIn("memory_available", info[0])

                for content, expected in [
                    ("2097152000", 2048000),
                    ("-1048576", 0),
                ]:
                    with open(avail_file, "w", encoding="ascii") as file:
                        file.write(content)
                    self.app.host._stats_cache_time = None
                    self.app.host._stats_cache_data = {}
                    _, info = self.app.host.get_vm_stats()
                    self.assertEqual(info[0]["memory_available"], expected)
                    self.assertNotIn("memory_available", info[1])
                    self.assertNotIn("memory_available", info[2])

                with open(avail_file, "w", encoding="ascii") as file:
                    file.write("garbage")
                self.app.host._stats_cache_time = None
                self.app.host._stats_cache_data = {}
                _, info = self.app.host.get_vm_stats()
                self.assertNotIn("memory_available", info[0])

    def test_100_clockvm(self):
        appvm = self.app.add_new_vm(
            "AppVM", name="test-vm", template=self.template, label="red"
        )
        self.assertIsNone(self.app.clockvm)
        self.assertNotIn("service.clocksync", appvm.features)
        self.assertNotIn("service.clocksync", self.template.features)
        self.app.clockvm = appvm
        self.assertIn("service.clocksync", appvm.features)
        self.assertTrue(appvm.features["service.clocksync"])
        self.app.clockvm = self.template
        self.assertNotIn("service.clocksync", appvm.features)
        self.assertIn("service.clocksync", self.template.features)
        self.assertTrue(self.template.features["service.clocksync"])

    def test_101_clockvm_reset(self):
        appvm = self.app.add_new_vm(
            "AppVM", name="test-vm", template=self.template, label="red"
        )
        self.app.clockvm = appvm
        self.assertIn("service.clocksync", appvm.features)
        del self.app.clockvm
        self.assertIsNone(self.app.clockvm)
        self.assertNotIn("service.clocksync", appvm.features)

    def test_110_netvm_loop(self):
        """Netvm loop through default_netvm"""
        netvm = self.app.add_new_vm(
            "AppVM", name="test-net", template=self.template, label="red"
        )
        try:
            self.app.default_netvm = None
            netvm.netvm = qubes.property.DEFAULT
            with self.assertRaises(ValueError):
                self.app.default_netvm = netvm
        finally:
            del netvm

    def test_111_netvm_loop(self):
        """Netvm loop through default_netvm"""
        netvm = self.app.add_new_vm(
            "AppVM", name="test-net", template=self.template, label="red"
        )
        try:
            netvm.netvm = None
            self.app.default_netvm = netvm
            with self.assertRaises(ValueError):
                netvm.netvm = qubes.property.DEFAULT
        finally:
            del netvm

    def test_112_default_guivm(self):
        class MyTestHolder(qubes.tests.TestEmitter, qubes.PropertyHolder):
            default_guivm = qubes.property(
                "default_guivm", default=(lambda self: "dom0")
            )

        holder = MyTestHolder(None)
        guivm = self.app.add_new_vm(
            "AppVM",
            name="sys-gui",
            guivm="dom0",
            template=self.template,
            label="red",
        )
        appvm = self.app.add_new_vm(
            "AppVM", name="test-vm", template=self.template, label="red"
        )
        holder.default_guivm = "sys-gui"
        self.assertEqual(holder.default_guivm, "sys-gui")
        self.assertIsNotNone(self.app.default_guivm)
        self.assertTrue(appvm.property_is_default("guivm"))
        self.app.default_guivm = guivm
        self.assertEventFired(
            holder,
            "property-set:default_guivm",
            kwargs={"name": "default_guivm", "newvalue": "sys-gui"},
        )

        self.assertIn("guivm-sys-gui", appvm.tags)

    def test_113_guivm(self):
        class MyTestHolder(qubes.tests.TestEmitter, qubes.PropertyHolder):
            guivm = qubes.property("guivm", default=lambda self: "dom0")

        holder = MyTestHolder(None)
        guivm = self.app.add_new_vm(
            "AppVM",
            name="sys-gui",
            guivm="dom0",
            template=self.template,
            label="red",
        )
        vncvm = self.app.add_new_vm(
            "AppVM",
            name="sys-vnc",
            guivm="dom0",
            template=self.template,
            label="red",
        )
        appvm = self.app.add_new_vm(
            "AppVM",
            name="test-vm",
            guivm="dom0",
            template=self.template,
            label="red",
        )
        holder.guivm = "sys-gui"
        self.assertEqual(holder.guivm, "sys-gui")
        self.assertEventFired(
            holder,
            "property-set:guivm",
            kwargs={"name": "guivm", "newvalue": "sys-gui"},
        )

        # Set GuiVM
        self.assertFalse(appvm.property_is_default("guivm"))
        appvm.guivm = guivm
        self.assertIn("guivm-sys-gui", appvm.tags)

        # Change GuiVM
        appvm.guivm = vncvm
        self.assertIn("guivm-sys-vnc", appvm.tags)
        self.assertNotIn("guivm-sys-gui", appvm.tags)

        # Empty GuiVM
        del appvm.guivm
        self.assertNotIn("guivm-sys-vnc", appvm.tags)
        self.assertNotIn("guivm-sys-gui", appvm.tags)
        self.assertNotIn("guivm-", appvm.tags)

    def test_114_default_audiovm(self):
        class MyTestHolder(qubes.tests.TestEmitter, qubes.PropertyHolder):
            default_audiovm = qubes.property(
                "default_audiovm", default=(lambda self: "dom0")
            )

        holder = MyTestHolder(None)
        audiovm = self.app.add_new_vm(
            "AppVM",
            name="sys-audio",
            audiovm="dom0",
            template=self.template,
            label="red",
        )
        appvm = self.app.add_new_vm(
            "AppVM", name="test-vm", template=self.template, label="red"
        )
        holder.default_audiovm = "sys-audio"
        self.assertEqual(holder.default_audiovm, "sys-audio")
        self.assertIsNotNone(self.app.default_audiovm)
        self.assertTrue(appvm.property_is_default("audiovm"))
        self.app.default_audiovm = audiovm
        self.assertEventFired(
            holder,
            "property-set:default_audiovm",
            kwargs={"name": "default_audiovm", "newvalue": "sys-audio"},
        )

        self.assertIn("audiovm-sys-audio", appvm.tags)

    def test_115_audiovm(self):
        class MyTestHolder(qubes.tests.TestEmitter, qubes.PropertyHolder):
            audiovm = qubes.property("audiovm", default=lambda self: "dom0")

        holder = MyTestHolder(None)
        audiovm = self.app.add_new_vm(
            "AppVM",
            name="sys-audio",
            audiovm="dom0",
            template=self.template,
            label="red",
        )
        guivm = self.app.add_new_vm(
            "AppVM",
            name="sys-gui",
            audiovm="dom0",
            template=self.template,
            label="red",
        )
        appvm = self.app.add_new_vm(
            "AppVM",
            name="test-vm",
            audiovm="dom0",
            template=self.template,
            label="red",
        )
        holder.audiovm = "sys-audio"
        self.assertEqual(holder.audiovm, "sys-audio")

        self.assertEventFired(
            holder,
            "property-set:audiovm",
            kwargs={"name": "audiovm", "newvalue": "sys-audio"},
        )

        # Set AudioVM
        self.assertFalse(appvm.property_is_default("audiovm"))
        appvm.audiovm = audiovm
        self.assertIn("audiovm-sys-audio", appvm.tags)

        # Change AudioVM
        appvm.audiovm = guivm
        self.assertIn("audiovm-sys-gui", appvm.tags)
        self.assertNotIn("audiovm-sys-audio", appvm.tags)

        # Empty AudioVM
        del appvm.audiovm
        self.assertNotIn("audiovm-sys-gui", appvm.tags)
        self.assertNotIn("audiovm-sys-audio", appvm.tags)
        self.assertNotIn("audiovm-", appvm.tags)

    def test_116_remotevm_add_and_remove(self):
        remotevm1 = self.app.add_new_vm(
            "RemoteVM", name="remote-vm1", label="blue"
        )
        self.app.add_new_vm("RemoteVM", name="remote-vm2", label="gray")
        self.app.add_new_vm(
            "AppVM",
            name="test-vm",
            template=self.template,
            label="red",
        )

        assert remotevm1 in self.app.domains
        del self.app.domains["remote-vm1"]
        assert "remote-vm1" not in self.app.domains

    def test_117_remotevm_status(self):
        remotevm1 = self.app.add_new_vm(
            "RemoteVM", name="remote-vm1", label="blue"
        )
        assert [
            remotevm1.get_power_state(),
            remotevm1.get_cputime(),
            remotevm1.get_mem(),
        ] == ["Running", 0, 0]

    @mock.patch("qubes.vm.qubesvm.QubesVM.untrusted_qdb")
    def test_118_remotevm_set_relayvm(self, mock_qubesdb):
        class MyTestHolder(qubes.tests.TestEmitter, qubes.PropertyHolder):
            relayvm = qubes.property("relayvm")
            transport_rpc = qubes.property("transport_rpc")

        localrelay = self.app.add_new_vm(
            "AppVM",
            name="local-relay",
            template=self.template,
            label="red",
        )
        # add QDB to localrelay
        test_qubesdb = TestQubesDB()
        mock_qubesdb.write.side_effect = test_qubesdb.write
        mock_qubesdb.rm.side_effect = test_qubesdb.rm
        localrelay.untrusted_qdb = test_qubesdb

        remotevm = self.app.add_new_vm(
            "RemoteVM", name="remote-vm", label="blue"
        )
        remotevm.remote_name = "myawesomevm"

        holder = MyTestHolder(None)
        holder.relayvm = "local-relay"
        holder.transport_rpc = "qubesair.SSHProxy"
        self.assertEqual(holder.relayvm, "local-relay")
        self.assertEqual(holder.transport_rpc, "qubesair.SSHProxy")

        self.assertEventFired(
            holder,
            "property-set:relayvm",
            kwargs={"name": "relayvm", "newvalue": "local-relay"},
        )

        self.assertEventFired(
            holder,
            "property-set:transport_rpc",
            kwargs={"name": "transport_rpc", "newvalue": "qubesair.SSHProxy"},
        )

        # Set RelayVM
        remotevm.relayvm = localrelay
        self.assertIn("relayvm-local-relay", remotevm.tags)

        # Read QDB path
        self.assertEqual(
            localrelay.untrusted_qdb.read("/remote/remote-vm"),
            remotevm.remote_name,
        )

    def test_119_remotevm_remove_pool(self):
        """Removing a pool works while a RemoteVM exists."""
        self.app.add_new_vm("RemoteVM", name="remote-vm", label="blue")
        pool = mock.Mock()
        pool.name = "test-pool"
        self.app.pools["test-pool"] = pool

        self.loop.run_until_complete(self.app.remove_pool("test-pool"))

        self.assertNotIn("test-pool", self.app.pools)

    def test_200_remove_template(self):
        self.app.add_new_vm(
            "AppVM", name="test-vm", template=self.template, label="red"
        )
        with mock.patch.object(self.app, "vmm"):
            with self.assertRaises(qubes.exc.QubesException):
                del self.app.domains[self.template]

    def test_201_remove_netvm(self):
        netvm = self.app.add_new_vm(
            "AppVM",
            name="test-netvm",
            template=self.template,
            provides_network=True,
            label="red",
        )
        appvm = self.app.add_new_vm(
            "AppVM", name="test-vm", template=self.template, label="red"
        )
        appvm.netvm = netvm
        with mock.patch.object(self.app, "vmm"):
            with self.assertRaises(qubes.exc.QubesVMInUseError):
                del self.app.domains[netvm]

    def test_202_remove_default_netvm(self):
        netvm = self.app.add_new_vm(
            "AppVM",
            name="test-netvm",
            template=self.template,
            provides_network=True,
            label="red",
        )
        netvm.netvm = None
        self.app.default_netvm = netvm
        with mock.patch.object(self.app, "vmm"):
            with self.assertRaises(qubes.exc.QubesVMInUseError):
                del self.app.domains[netvm]

    def test_203_remove_default_dispvm(self):
        appvm = self.app.add_new_vm(
            "AppVM", name="test-appvm", template=self.template, label="red"
        )
        appvm.template_for_dispvms = True
        self.app.default_dispvm = appvm
        with mock.patch.object(self.app, "vmm"):
            with self.assertRaises(qubes.exc.QubesVMInUseError):
                del self.app.domains[appvm]

    def test_204_remove_appvm_used_as_default_dispvm(self):
        appvm = self.app.add_new_vm(
            "AppVM",
            name="test-appvm",
            template=self.template,
            label="red",
            template_for_dispvms=True,
        )
        self.app.add_new_vm(
            "AppVM",
            name="test-appvm2",
            template=self.template,
            default_dispvm=appvm,
            label="red",
        )
        with mock.patch.object(self.app, "vmm"):
            with self.assertRaises(qubes.exc.QubesVMInUseError):
                del self.app.domains[appvm]

    def test_205_remove_appvm_used_as_template_of_dispvm(self):
        appvm = self.app.add_new_vm(
            "AppVM",
            name="test-appvm",
            template=self.template,
            template_for_dispvms=True,
            label="red",
        )
        self.app.add_new_vm(
            "DispVM", name="test-dispvm", template=appvm, label="red"
        )
        with mock.patch.object(self.app, "vmm"):
            with self.assertRaises(qubes.exc.QubesVMInUseError):
                del self.app.domains[appvm]

    def test_205_remove_appvm_dispvm_preload(self):
        appvm = self.app.add_new_vm(
            "AppVM",
            name="test-appvm",
            template=self.template,
            template_for_dispvms=True,
            label="red",
        )
        dispvm = self.app.add_new_vm(
            "DispVM", name="test-dispvm", template=appvm, label="red"
        )
        dispvm_alt = self.app.add_new_vm(
            "DispVM", name="test-dispvm-alt", template=appvm, label="red"
        )
        with mock.patch.object(self.app, "vmm"):
            with self.assertRaises(qubes.exc.QubesVMInUseError):
                del self.app.domains[appvm]

        with mock.patch.object(self.app, "vmm"):
            with mock.patch.object(appvm, "fire_event_async"):
                appvm.features["preload-dispvm-max"] = "1"
                appvm.features["preload-dispvm"] = str(dispvm.name)
                with self.assertRaises(qubes.exc.QubesVMInUseError):
                    del self.app.domains[appvm]

        with mock.patch.object(self.app, "vmm"):
            with mock.patch.object(appvm, "fire_event_async"):
                appvm.features["preload-dispvm-max"] = "2"
                appvm.features["preload-dispvm"] = dispvm.name
                appvm.features["preload-dispvm"] = (
                    dispvm.name + " " + dispvm_alt.name
                )
                del self.app.domains[appvm]

    def test_206_remove_attached(self):
        # See also qubes.tests.api_admin.
        vm = self.app.add_new_vm(
            "AppVM", name="test-vm", template=self.template, label="red"
        )
        assignment = mock.Mock(port_id="1234")
        vm.get_provided_assignments = lambda: [assignment]
        with self.assertRaises(qubes.exc.QubesVMInUseError):
            del self.app.domains[vm]

    def test_207_default_kernel(self):
        with self.assertRaises(qubes.exc.QubesPropertyValueError):
            # invalid path check
            self.app.default_kernel = "unittest_Evil_Maid_Kernel"
        with self.assertRaises(qubes.exc.QubesPropertyValueError):
            # vmlinuz check
            with mock.patch("os.path.exists") as existence:
                existence.side_effect = [True, False]
                self.app.default_kernel = "unittest_GNU_Hurd_1.0.0"

    def test_207_default_kernel_reset(self):
        with mock.patch("os.path.exists", return_value=True):
            self.app.default_kernel = "unittest_kernel"
        with self.assertRaises(qubes.exc.QubesValueError):
            del self.app.default_kernel
        self.assertEqual(self.app.default_kernel, "unittest_kernel")

    def test_208_default_netvm_change(self):
        netvm1 = self.app.add_new_vm(
            "AppVM",
            name="netvm1",
            template=self.template,
            label="red",
            provides_network=True,
            netvm=None,
        )
        netvm2 = self.app.add_new_vm(
            "AppVM",
            name="netvm2",
            template=self.template,
            label="red",
            provides_network=True,
            netvm=None,
        )
        self.app.default_netvm = netvm1
        with (
            mock.patch("qubes.vm.qubesvm.QubesVM.is_running", lambda x: True),
            mock.patch(
                "qubes.vm.mix.net.NetVMMixin.attach_network"
            ) as mock_attach,
            mock.patch(
                "qubes.vm.mix.net.NetVMMixin.detach_network"
            ) as mock_detach,
            mock.patch("qubes.vm.qubesvm.QubesVM.create_qdb_entries"),
        ):

            self.app.default_netvm = netvm2
            mock_detach.assert_called()
            mock_attach.assert_called()

        self.app.default_netvm = None

    def test_209_default_netvm_reset(self):
        netvm = self.app.add_new_vm(
            "AppVM",
            name="netvm1",
            template=self.template,
            label="red",
            provides_network=True,
            netvm=None,
        )
        appvm = self.app.add_new_vm(
            "AppVM", name="test-vm", template=self.template, label="red"
        )
        self.app.default_netvm = netvm
        self.assertIs(appvm.netvm, netvm)
        with (
            mock.patch("qubes.vm.qubesvm.QubesVM.is_running", lambda x: True),
            mock.patch(
                "qubes.vm.mix.net.NetVMMixin.attach_network"
            ) as mock_attach,
            mock.patch(
                "qubes.vm.mix.net.NetVMMixin.detach_network"
            ) as mock_detach,
            mock.patch("qubes.vm.qubesvm.QubesVM.create_qdb_entries"),
        ):
            del self.app.default_netvm
            self.assertIsNone(appvm.netvm)
            mock_detach.assert_called()
            mock_attach.assert_not_called()

            mock_detach.reset_mock()
            self.app.default_netvm = netvm
            mock_detach.assert_not_called()
            mock_attach.assert_called()

        self.app.default_netvm = None

    def test_300_preload_default_dispvm(self):
        """Fire event for new setting from no previous one."""
        self.appvm.features["preload-dispvm-max"] = "1"
        with mock.patch.object(self.appvm, "fire_event_async") as mock_events:
            self.app.default_dispvm = self.appvm
            mock_events.assert_not_called()

        self.app.default_dispvm = None
        del self.appvm.features["preload-dispvm-max"]
        self.app.domains["dom0"].features["preload-dispvm-max"] = "1"
        with mock.patch.object(self.appvm, "fire_event_async") as mock_events:
            self.app.default_dispvm = self.appvm
            mock_events.assert_called_once_with(
                "domain-preload-dispvm-start", reason=mock.ANY
            )

    def test_301_preload_default_dispvm_change(self):
        """Fire event for old and new setting."""
        self.appvm.features["preload-dispvm-max"] = "1"
        self.app.default_dispvm = self.appvm
        self.appvm_alt.features["preload-dispvm-max"] = "1"
        # Global is not set and thus there are no events.
        with (
            mock.patch.object(self.appvm, "fire_event_async") as mock_old,
            mock.patch.object(self.appvm_alt, "fire_event_async") as mock_new,
        ):
            self.app.default_dispvm = self.appvm_alt
            mock_old.assert_not_called()
            mock_new.assert_not_called()

        self.app.domains["dom0"].features["preload-dispvm-max"] = "1"
        self.app.default_dispvm = self.appvm
        self.appvm.features["preload-dispvm-max"] = "2"
        self.appvm_alt.features["preload-dispvm-max"] = "2"
        with (
            mock.patch.object(self.appvm, "fire_event_async") as mock_old,
            mock.patch.object(self.appvm_alt, "fire_event_async") as mock_new,
        ):
            self.app.default_dispvm = self.appvm_alt
            mock_old.assert_called_once_with(
                "domain-preload-dispvm-start", reason=mock.ANY
            )
            mock_new.assert_called_once_with(
                "domain-preload-dispvm-start", reason=mock.ANY
            )

    def test_302_preload_default_dispvm_change_noop(self):
        """If global feature has the same value as the new and old setting,
        don't fire the event.
        """
        self.appvm.features["preload-dispvm-max"] = "1"
        self.appvm_alt.features["preload-dispvm-max"] = "1"
        self.app.domains["dom0"].features["preload-dispvm-max"] = "1"
        self.app.default_dispvm = self.appvm
        with (
            mock.patch.object(self.appvm, "fire_event_async") as mock_old,
            mock.patch.object(self.appvm_alt, "fire_event_async") as mock_new,
        ):
            self.app.default_dispvm = self.appvm_alt
            mock_old.assert_not_called()
            mock_new.assert_not_called()

    def test_303_preload_default_dispvm_change_partial_noop(self):
        """If global feature has the same value as the new or old setting,
        don't fire the event.
        """
        self.appvm.features["preload-dispvm-max"] = "2"
        self.appvm_alt.features["preload-dispvm-max"] = "1"
        self.app.domains["dom0"].features["preload-dispvm-max"] = "2"
        self.app.default_dispvm = self.appvm
        with (
            mock.patch.object(self.appvm, "fire_event_async") as mock_old,
            mock.patch.object(self.appvm_alt, "fire_event_async") as mock_new,
        ):
            self.app.default_dispvm = self.appvm_alt
            mock_old.assert_not_called()
            mock_new.assert_called_once_with(
                "domain-preload-dispvm-start", reason=mock.ANY
            )

    def test_304_event_default_dispvm(self):
        self.appvm.template_for_dispvms = False
        with self.assertRaises(qubes.exc.QubesPropertyValueError):
            self.app.default_dispvm = self.appvm
        self.appvm.template_for_dispvms = True
        self.app.default_dispvm = self.appvm

    def test_305_event_management_dispvm(self):
        self.appvm.template_for_dispvms = False
        with self.assertRaises(qubes.exc.QubesPropertyValueError):
            self.app.management_dispvm = self.appvm
        self.appvm.template_for_dispvms = True
        self.app.management_dispvm = self.appvm

    def test_306_event_default_allowed_reboots(self):
        with self.assertRaises(ValueError):
            self.app.default_allowed_reboots = "str"

        # Prefer app setting.
        self.app.default_allowed_reboots = 4
        self.assertEqual(self.appvm.allowed_reboots, 4)

        # Prefer template setting.
        self.appvm.template.allowed_reboots = -1
        self.app.default_allowed_reboots = 0
        self.assertEqual(self.appvm.allowed_reboots, -1)

        # Prefer qube setting.
        self.appvm.allowed_reboots = 3
        self.assertEqual(self.appvm.allowed_reboots, 3)

        # Reset to template setting.
        del self.appvm.allowed_reboots
        self.assertEqual(self.appvm.allowed_reboots, -1)

    def test_310_register_event_handlers_refreshes_is_running_on_reconnect(
        self,
    ):
        """After a libvirt reconnect, stale domain handles and cached
        _is_running must be cleared so a VM that stopped during the restart is
        reconciled via on_libvirt_domain_stopped(), without clobbering
        still-running or starting VMs."""
        import libvirt

        old_offline = self.app.vmm._offline_mode
        old_libvirt_conn = self.app.vmm._libvirt_conn
        old_cb_id = self.app._domain_event_callback_id
        self.addCleanup(setattr, self.app.vmm, "_offline_mode", old_offline)
        self.addCleanup(
            setattr, self.app.vmm, "_libvirt_conn", old_libvirt_conn
        )
        self.addCleanup(
            setattr, self.app, "_domain_event_callback_id", old_cb_id
        )

        stopped_domain = mock.Mock()
        stopped_domain.isActive.return_value = False
        running_domain = mock.Mock()
        running_domain.isActive.return_value = True
        domains_by_uuid = {
            self.appvm.uuid.bytes: stopped_domain,
            self.appvm_alt.uuid.bytes: running_domain,
        }

        new_conn = mock.Mock()
        new_conn.domainEventRegisterAny.return_value = 99
        new_conn.lookupByUUID.side_effect = lambda uuid: domains_by_uuid[uuid]
        old_conn = mock.Mock()
        self.app.vmm._offline_mode = False
        self.app.vmm._libvirt_conn = new_conn
        self.app._domain_event_callback_id = 42

        # Already halted VM: stale handle is dropped, no libvirt lookup needed.
        self.template._is_running = False
        self.template._libvirt_domain = mock.Mock()

        # Was running before restart, stopped during restart.
        self.appvm._is_running = True
        self.appvm._power_state = "Running"
        self.appvm._libvirt_domain = mock.Mock()

        # Still running (and mid-shutdown) after restart.
        self.appvm_alt._is_running = True
        self.appvm_alt._power_state = "Halting"
        self.appvm_alt._libvirt_domain = mock.Mock()

        with (
            mock.patch.object(
                self.appvm, "on_libvirt_domain_stopped"
            ) as mock_stopped_cb,
            mock.patch.object(
                self.appvm_alt, "on_libvirt_domain_stopped"
            ) as mock_running_cb,
            mock.patch.object(
                self.template, "on_libvirt_domain_stopped"
            ) as mock_template_cb,
        ):
            self.app.register_event_handlers(old_connection=old_conn)

        old_conn.domainEventDeregisterAny.assert_called_once_with(42)
        new_conn.domainEventRegisterAny.assert_called_once_with(
            None,
            libvirt.VIR_DOMAIN_EVENT_ID_LIFECYCLE,
            self.app._domain_event_callback,
            None,
        )
        self.assertEqual(self.app._domain_event_callback_id, 99)
        self.assertIsNone(self.template._libvirt_domain)
        self.assertIs(self.appvm._libvirt_domain, stopped_domain)
        self.assertIs(self.appvm_alt._libvirt_domain, running_domain)
        stopped_domain.isActive.assert_called_once_with()
        running_domain.isActive.assert_called_once_with()
        mock_stopped_cb.assert_called_once_with(
            detail=libvirt.VIR_DOMAIN_EVENT_STOPPED_SHUTDOWN
        )
        mock_running_cb.assert_not_called()
        mock_template_cb.assert_not_called()
        self.assertFalse(self.appvm._is_running)
        self.assertTrue(self.appvm_alt._is_running)
        # Do not clobber in-progress power state on a still-running VM.
        self.assertEqual(self.appvm_alt._power_state, "Halting")

    def test_311_register_event_handlers_without_old_conn_keeps_cache(self):
        """Initial registration (old_connection=None) must not reset cached
        _is_running or call on_libvirt_domain_stopped()."""
        old_offline = self.app.vmm._offline_mode
        old_libvirt_conn = self.app.vmm._libvirt_conn
        old_cb_id = self.app._domain_event_callback_id
        self.addCleanup(setattr, self.app.vmm, "_offline_mode", old_offline)
        self.addCleanup(
            setattr, self.app.vmm, "_libvirt_conn", old_libvirt_conn
        )
        self.addCleanup(
            setattr, self.app, "_domain_event_callback_id", old_cb_id
        )

        new_conn = mock.Mock()
        new_conn.domainEventRegisterAny.return_value = 77
        self.app.vmm._offline_mode = False
        self.app.vmm._libvirt_conn = new_conn
        self.appvm._is_running = True
        domain = mock.Mock()
        domain.isActive.return_value = False
        self.appvm._libvirt_domain = domain

        with mock.patch.object(
            self.appvm, "on_libvirt_domain_stopped"
        ) as mock_stopped_cb:
            self.app.register_event_handlers()

        domain.isActive.assert_not_called()
        mock_stopped_cb.assert_not_called()
        self.assertTrue(self.appvm._is_running)
        self.assertEqual(self.app._domain_event_callback_id, 77)

    def test_312_register_event_handlers_skips_transient_and_handles_error(
        self,
    ):
        """Reconnect must not clobber a VM in Transient startup state and must
        continue reconciling remaining VMs if one raises libvirtError."""
        import libvirt

        old_offline = self.app.vmm._offline_mode
        old_libvirt_conn = self.app.vmm._libvirt_conn
        old_cb_id = self.app._domain_event_callback_id
        self.addCleanup(setattr, self.app.vmm, "_offline_mode", old_offline)
        self.addCleanup(
            setattr, self.app.vmm, "_libvirt_conn", old_libvirt_conn
        )
        self.addCleanup(
            setattr, self.app, "_domain_event_callback_id", old_cb_id
        )

        libvirt_err = libvirt.libvirtError("libvirt lookup failed")
        stopped_domain = mock.Mock()
        stopped_domain.isActive.return_value = False

        def lookup(uuid):
            if uuid == self.appvm.uuid.bytes:
                raise libvirt_err
            return stopped_domain

        new_conn = mock.Mock()
        new_conn.domainEventRegisterAny.return_value = 101
        new_conn.lookupByUUID.side_effect = lookup
        self.app.vmm._offline_mode = False
        self.app.vmm._libvirt_conn = new_conn

        self.template._is_running = True
        self.template._power_state = "Transient"
        self.template._libvirt_domain = mock.Mock()

        self.appvm._is_running = True
        self.appvm._libvirt_domain = mock.Mock()

        self.appvm_alt._is_running = True
        self.appvm_alt._libvirt_domain = mock.Mock()

        with (
            mock.patch.object(
                libvirt_err,
                "get_error_code",
                return_value=libvirt.VIR_ERR_NO_DOMAIN + 1,
            ),
            mock.patch.object(
                self.template, "on_libvirt_domain_stopped"
            ) as mock_template_cb,
            mock.patch.object(
                self.appvm, "on_libvirt_domain_stopped"
            ) as mock_err_cb,
            mock.patch.object(
                self.appvm_alt, "on_libvirt_domain_stopped"
            ) as mock_after_cb,
            mock.patch.object(self.app.log, "exception") as mock_log_exc,
        ):
            self.app.register_event_handlers(old_connection=mock.Mock())

        self.assertIsNone(self.template._libvirt_domain)
        self.assertEqual(self.template._power_state, "Transient")
        mock_template_cb.assert_not_called()
        mock_err_cb.assert_not_called()
        mock_log_exc.assert_called_once()
        mock_after_cb.assert_called_once_with(
            detail=libvirt.VIR_DOMAIN_EVENT_STOPPED_SHUTDOWN
        )

    @qubes.tests.skipUnlessGit
    def test_900_example_xml_in_doc(self):
        path = os.path.join(qubes.tests.in_git, "doc/example.xml")
        with open(path, "rb") as file:
            tree = lxml.etree.parse(file)
        self.assertXMLIsValid(tree, "qubes.rng")
