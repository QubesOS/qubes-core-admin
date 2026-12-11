#
# The Qubes OS Project, https://www.qubes-os.org/
#
# Copyright (C) 2016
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

import contextlib
import datetime
import logging
import shutil
import tempfile
import os

import asyncio
import lxml.etree
import unittest

import qubes.exc
import qubes.firewall
import qubes.tests


class TestOption(qubes.firewall.RuleChoice):
    opt1 = "opt1"
    opt2 = "opt2"
    another = "another"


class TestVMM(object):
    def __init__(self):
        self.offline_mode = True


class TestApp(object):
    def __init__(self):
        self.vmm = TestVMM()
        self.domains = set()


class TestVM(object):
    def __init__(self):
        self.name = "test-vm"
        self.firewall_conf = "test-firewall.xml"
        self.dir_path = "/tmp"
        self.app = TestApp()
        self.app.domains.add(self)
        self.log = logging.getLogger("qubes.tests.firewall")

    def fire_event(self, event):
        pass


# noinspection PyPep8Naming
class TC_00_RuleChoice(qubes.tests.QubesTestCase):
    def test_000_accept_allowed(self):
        with self.assertNotRaises(ValueError):
            TestOption("opt1")
            TestOption("opt2")
            TestOption("another")

    def test_001_value_list(self):
        instance = TestOption("opt1")
        self.assertEqual(
            set(instance.allowed_values), {"opt1", "opt2", "another"}
        )

    def test_010_reject_others(self):
        self.assertRaises(ValueError, lambda: TestOption("invalid"))


class TC_01_Action(qubes.tests.QubesTestCase):
    def test_000_allowed_values(self):
        with self.assertNotRaises(ValueError):
            instance = qubes.firewall.Action("accept")
        self.assertEqual(set(instance.allowed_values), {"accept", "drop"})

    def test_001_rule(self):
        instance = qubes.firewall.Action("accept")
        self.assertEqual(instance.rule, "action=accept")
        self.assertEqual(instance.api_rule, "action=accept")


# noinspection PyPep8Naming
class TC_02_Proto(qubes.tests.QubesTestCase):
    def test_000_allowed_values(self):
        with self.assertNotRaises(ValueError):
            instance = qubes.firewall.Proto("tcp")
        self.assertEqual(set(instance.allowed_values), {"tcp", "udp", "icmp"})

    def test_001_rule(self):
        instance = qubes.firewall.Proto("tcp")
        self.assertEqual(instance.rule, "proto=tcp")
        self.assertEqual(instance.api_rule, "proto=tcp")


# noinspection PyPep8Naming
class TC_02_DstHost(qubes.tests.QubesTestCase):
    def test_000_hostname(self):
        with self.assertNotRaises(ValueError):
            instance = qubes.firewall.DstHost("qubes-os.org")
        self.assertEqual(instance.type, "dsthost")

    def test_001_ipv4(self):
        with self.assertNotRaises(ValueError):
            instance = qubes.firewall.DstHost("127.0.0.1")
        self.assertEqual(instance.type, "dst4")
        self.assertEqual(instance.prefixlen, 32)
        self.assertEqual(str(instance), "127.0.0.1/32")
        self.assertEqual(instance.rule, "dst4=127.0.0.1/32")

    def test_002_ipv4_prefixlen(self):
        with self.assertNotRaises(ValueError):
            instance = qubes.firewall.DstHost("127.0.0.0", 8)
        self.assertEqual(instance.type, "dst4")
        self.assertEqual(instance.prefixlen, 8)
        self.assertEqual(str(instance), "127.0.0.0/8")
        self.assertEqual(instance.rule, "dst4=127.0.0.0/8")

    def test_003_ipv4_parse_prefixlen(self):
        with self.assertNotRaises(ValueError):
            instance = qubes.firewall.DstHost("127.0.0.0/8")
        self.assertEqual(instance.type, "dst4")
        self.assertEqual(instance.prefixlen, 8)
        self.assertEqual(str(instance), "127.0.0.0/8")
        self.assertEqual(instance.rule, "dst4=127.0.0.0/8")

    def test_004_ipv4_invalid_prefix(self):
        with self.assertRaises(ValueError):
            qubes.firewall.DstHost("127.0.0.0/33")
        with self.assertRaises(ValueError):
            qubes.firewall.DstHost("127.0.0.0", 33)
        with self.assertRaises(ValueError):
            qubes.firewall.DstHost("127.0.0.0/-1")

    def test_005_ipv4_reject_shortened(self):
        # not strictly required, but ppl are used to it
        with self.assertRaises(ValueError):
            qubes.firewall.DstHost("127/8")

    def test_006_ipv4_invalid_addr(self):
        with self.assertRaises(ValueError):
            qubes.firewall.DstHost("137.327.0.0/16")
        with self.assertRaises(ValueError):
            qubes.firewall.DstHost("1.2.3.4.5/32")

    @unittest.expectedFailure
    def test_007_ipv4_invalid_network(self):
        with self.assertRaises(ValueError):
            qubes.firewall.DstHost("127.0.0.1/32")

    def test_010_ipv6(self):
        with self.assertNotRaises(ValueError):
            instance = qubes.firewall.DstHost("2001:abcd:efab::3")
        self.assertEqual(instance.type, "dst6")
        self.assertEqual(instance.prefixlen, 128)
        self.assertEqual(str(instance), "2001:abcd:efab::3/128")
        self.assertEqual(instance.rule, "dst6=2001:abcd:efab::3/128")
        self.assertEqual(instance.api_rule, "dst6=2001:abcd:efab::3/128")

    def test_011_ipv6_prefixlen(self):
        with self.assertNotRaises(ValueError):
            instance = qubes.firewall.DstHost("2001:abcd:efab::", 64)
        self.assertEqual(instance.type, "dst6")
        self.assertEqual(instance.prefixlen, 64)
        self.assertEqual(str(instance), "2001:abcd:efab::/64")
        self.assertEqual(instance.rule, "dst6=2001:abcd:efab::/64")
        self.assertEqual(instance.api_rule, "dst6=2001:abcd:efab::/64")

    def test_012_ipv6_parse_prefixlen(self):
        with self.assertNotRaises(ValueError):
            instance = qubes.firewall.DstHost("2001:abcd:efab::/64")
        self.assertEqual(instance.type, "dst6")
        self.assertEqual(instance.prefixlen, 64)
        self.assertEqual(str(instance), "2001:abcd:efab::/64")
        self.assertEqual(instance.rule, "dst6=2001:abcd:efab::/64")
        self.assertEqual(instance.api_rule, "dst6=2001:abcd:efab::/64")

    def test_013_ipv6_invalid_prefix(self):
        with self.assertRaises(ValueError):
            qubes.firewall.DstHost("2001:abcd:efab::3/129")
        with self.assertRaises(ValueError):
            qubes.firewall.DstHost("2001:abcd:efab::3", 129)
        with self.assertRaises(ValueError):
            qubes.firewall.DstHost("2001:abcd:efab::3/-1")

    def test_014_ipv6_invalid_addr(self):
        with self.assertRaises(ValueError):
            qubes.firewall.DstHost("2001:abcd:efab0123::3/128")
        with self.assertRaises(ValueError):
            qubes.firewall.DstHost("2001:abcd:efab:3/128")
        with self.assertRaises(ValueError):
            qubes.firewall.DstHost("2001:abcd:efab:a:a:a:a:a:a:3/128")
        with self.assertRaises(ValueError):
            qubes.firewall.DstHost("2001:abcd:efgh::3/128")

    @unittest.expectedFailure
    def test_015_ipv6_invalid_network(self):
        with self.assertRaises(ValueError):
            qubes.firewall.DstHost("2001:abcd:efab::3/64")

    def test_020_invalid_hostname(self):
        with self.assertRaises(ValueError):
            qubes.firewall.DstHost("www  qubes-os.org")
        with self.assertRaises(ValueError):
            qubes.firewall.DstHost("https://qubes-os.org")

    def test_021_none_value(self):
        with self.assertRaises(ValueError):
            qubes.firewall.DstHost(None)


class TC_03_DstPorts(qubes.tests.QubesTestCase):
    def test_000_single_str(self):
        with self.assertNotRaises(ValueError):
            instance = qubes.firewall.DstPorts("80")
        self.assertEqual(str(instance), "80")
        self.assertEqual(instance.range, [80, 80])
        self.assertEqual(instance.rule, "dstports=80-80")
        self.assertEqual(instance.api_rule, "dstports=80-80")

    def test_001_single_int(self):
        with self.assertNotRaises(ValueError):
            instance = qubes.firewall.DstPorts(80)
        self.assertEqual(str(instance), "80")
        self.assertEqual(instance.range, [80, 80])
        self.assertEqual(instance.rule, "dstports=80-80")
        self.assertEqual(instance.api_rule, "dstports=80-80")

    def test_002_range(self):
        with self.assertNotRaises(ValueError):
            instance = qubes.firewall.DstPorts("80-90")
        self.assertEqual(str(instance), "80-90")
        self.assertEqual(instance.range, [80, 90])
        self.assertEqual(instance.rule, "dstports=80-90")

    def test_003_invalid(self):
        with self.assertRaises(ValueError):
            qubes.firewall.DstPorts("80-90-100")
        with self.assertRaises(ValueError):
            qubes.firewall.DstPorts("abcdef")
        with self.assertRaises(ValueError):
            qubes.firewall.DstPorts("80 90")
        with self.assertRaises(ValueError):
            qubes.firewall.DstPorts("")

    def test_004_reversed_range(self):
        with self.assertRaises(ValueError):
            qubes.firewall.DstPorts("100-20")

    def test_005_out_of_range(self):
        with self.assertRaises(ValueError):
            qubes.firewall.DstPorts("1000000000000")
        with self.assertRaises(ValueError):
            qubes.firewall.DstPorts(1000000000000)
        with self.assertRaises(ValueError):
            qubes.firewall.DstPorts("1-1000000000000")


class TC_04_IcmpType(qubes.tests.QubesTestCase):
    def test_000_number(self):
        with self.assertNotRaises(ValueError):
            instance = qubes.firewall.IcmpType(8)
        self.assertEqual(str(instance), "8")
        self.assertEqual(instance.rule, "icmptype=8")

    def test_001_str(self):
        with self.assertNotRaises(ValueError):
            instance = qubes.firewall.IcmpType("8")
        self.assertEqual(str(instance), "8")
        self.assertEqual(instance.rule, "icmptype=8")
        self.assertEqual(instance.api_rule, "icmptype=8")

    def test_002_invalid(self):
        with self.assertRaises(ValueError):
            qubes.firewall.IcmpType(600)
        with self.assertRaises(ValueError):
            qubes.firewall.IcmpType(-1)
        with self.assertRaises(ValueError):
            qubes.firewall.IcmpType("abcde")
        with self.assertRaises(ValueError):
            qubes.firewall.IcmpType("")


class TC_05_SpecialTarget(qubes.tests.QubesTestCase):
    def test_000_allowed_values(self):
        with self.assertNotRaises(ValueError):
            instance = qubes.firewall.SpecialTarget("dns")
        self.assertEqual(set(instance.allowed_values), {"dns"})

    def test_001_rule(self):
        instance = qubes.firewall.SpecialTarget("dns")
        self.assertEqual(instance.rule, "specialtarget=dns")
        self.assertEqual(instance.api_rule, "specialtarget=dns")


class TC_06_Expire(qubes.tests.QubesTestCase):
    def test_000_number(self):
        with self.assertNotRaises(ValueError):
            instance = qubes.firewall.Expire(1463292452)
        self.assertEqual(str(instance), "1463292452")
        self.assertEqual(instance.api_rule, "expire=1463292452")
        self.assertEqual(
            instance.datetime, datetime.datetime.fromtimestamp(1463292452)
        )
        self.assertIsNone(instance.rule)

    def test_001_str(self):
        with self.assertNotRaises(ValueError):
            instance = qubes.firewall.Expire("1463292452")
        self.assertEqual(str(instance), "1463292452")
        self.assertEqual(
            instance.datetime, datetime.datetime.fromtimestamp(1463292452)
        )
        self.assertIsNone(instance.rule)

    def test_002_invalid(self):
        with self.assertRaises(ValueError):
            qubes.firewall.Expire("abcdef")
        with self.assertRaises(ValueError):
            qubes.firewall.Expire("")

    def test_003_expired(self):
        with self.assertNotRaises(ValueError):
            instance = qubes.firewall.Expire("1463292452")
        self.assertTrue(instance.expired)
        with self.assertNotRaises(ValueError):
            instance = qubes.firewall.Expire("2583292452")
        self.assertFalse(instance.expired)


class TC_07_Comment(qubes.tests.QubesTestCase):
    def test_000_str(self):
        with self.assertNotRaises(ValueError):
            instance = qubes.firewall.Comment("Some comment")
        self.assertEqual(str(instance), "Some comment")
        self.assertEqual(instance.api_rule, "comment=Some comment")
        self.assertIsNone(instance.rule)

    def test_001_invalid(self):
        for comment in ("Access?", "Access!", "a\tb", "ä"):
            with self.subTest(comment=comment):
                with self.assertRaisesRegex(
                    qubes.exc.QubesValueError, "Invalid firewall comment"
                ):
                    qubes.firewall.Comment(comment)


class TC_08_Rule(qubes.tests.QubesTestCase):
    def test_000_simple(self):
        with self.assertNotRaises(ValueError):
            rule = qubes.firewall.Rule(None, action="accept", proto="icmp")
        self.assertEqual(rule.rule, "action=accept proto=icmp")
        self.assertIsNone(rule.dsthost)
        self.assertIsNone(rule.dstports)
        self.assertIsNone(rule.icmptype)
        self.assertIsNone(rule.comment)
        self.assertIsNone(rule.expire)
        self.assertEqual(str(rule.action), "accept")
        self.assertEqual(str(rule.proto), "icmp")

    def test_001_expire(self):
        with self.assertNotRaises(ValueError):
            # date in the past
            rule = qubes.firewall.Rule(
                None, action="accept", proto="icmp", expire="1463292452"
            )
        self.assertIsNone(rule.rule)

        with self.assertNotRaises(ValueError):
            date_in_future = (
                int(datetime.datetime.timestamp(datetime.datetime.now()))
                + 10**6
            )
            rule = qubes.firewall.Rule(
                None, action="accept", proto="icmp", expire=str(date_in_future)
            )
        self.assertIsNotNone(rule.rule)

    def test_002_dstports(self):
        with self.assertNotRaises(ValueError):
            rule = qubes.firewall.Rule(
                None, action="accept", proto="tcp", dstports=80
            )
        self.assertEqual(str(rule.dstports), "80")
        with self.assertNotRaises(ValueError):
            rule = qubes.firewall.Rule(
                None, action="accept", proto="udp", dstports=80
            )
        self.assertEqual(str(rule.dstports), "80")

    def test_003_reject_invalid(self):
        with self.assertRaises((ValueError, AssertionError)):
            # missing action
            qubes.firewall.Rule(None, proto="icmp")
        with self.assertRaises(ValueError):
            # not proto=tcp or proto=udp for dstports
            qubes.firewall.Rule(
                None, action="accept", proto="icmp", dstports=80
            )
        with self.assertRaises(ValueError):
            # not proto=tcp or proto=udp for dstports
            qubes.firewall.Rule(None, action="accept", dstports=80)
        with self.assertRaises(ValueError):
            # not proto=icmp for icmptype
            qubes.firewall.Rule(None, action="accept", proto="tcp", icmptype=8)
        with self.assertRaises(ValueError):
            # not proto=icmp for icmptype
            qubes.firewall.Rule(None, action="accept", icmptype=8)

    def test_004_proto_change(self):
        rule = qubes.firewall.Rule(None, action="accept", proto="tcp")
        with self.assertNotRaises(ValueError):
            rule.proto = "udp"
        self.assertEqual(rule.rule, "action=accept proto=udp")
        rule = qubes.firewall.Rule(
            None, action="accept", proto="tcp", dstports=80
        )
        with self.assertNotRaises(ValueError):
            rule.proto = "udp"
        self.assertEqual(rule.rule, "action=accept proto=udp dstports=80-80")
        rule = qubes.firewall.Rule(None, action="accept")
        with self.assertNotRaises(ValueError):
            rule.proto = "udp"
        self.assertEqual(rule.rule, "action=accept proto=udp")
        with self.assertNotRaises(ValueError):
            rule.dstports = 80
        self.assertEqual(rule.rule, "action=accept proto=udp dstports=80-80")
        with self.assertNotRaises(ValueError):
            rule.proto = "icmp"
        self.assertEqual(rule.rule, "action=accept proto=icmp")
        self.assertIsNone(rule.dstports)
        rule.icmptype = 8
        self.assertEqual(rule.rule, "action=accept proto=icmp icmptype=8")
        with self.assertNotRaises(ValueError):
            rule.proto = qubes.property.DEFAULT
        self.assertEqual(rule.rule, "action=accept")
        self.assertIsNone(rule.dstports)

    def test_008_from_api_string(self):
        rule_txt = "action=drop proto=tcp dstports=80-80"
        with self.assertNotRaises(ValueError):
            rule = qubes.firewall.Rule.from_api_string(rule_txt)
        self.assertEqual(rule.dstports.range, [80, 80])
        self.assertEqual(rule.proto, "tcp")
        self.assertEqual(rule.action, "drop")
        self.assertIsNone(rule.dsthost)
        self.assertIsNone(rule.expire)
        self.assertIsNone(rule.comment)
        self.assertEqual(rule.api_rule, rule_txt)

    def test_009_from_api_string(self):
        rule_txt = (
            "action=accept expire=2063292452 proto=tcp "
            "comment=Some comment, with spaces"
        )
        with self.assertNotRaises(ValueError):
            rule = qubes.firewall.Rule.from_api_string(rule_txt)
        self.assertEqual(rule.comment, "Some comment, with spaces")
        self.assertEqual(rule.proto, "tcp")
        self.assertEqual(rule.action, "accept")
        self.assertEqual(rule.expire, "2063292452")
        self.assertIsNone(rule.dstports)
        self.assertIsNone(rule.dsthost)
        self.assertEqual(rule.api_rule, rule_txt)


class TC_10_Firewall(qubes.tests.QubesTestCase):
    def setUp(self):
        super(TC_10_Firewall, self).setUp()
        self.vm = TestVM()
        firewall_path = os.path.join("/tmp", self.vm.firewall_conf)
        if os.path.exists(firewall_path):
            os.unlink(firewall_path)

    def tearDown(self):
        firewall_path = os.path.join("/tmp", self.vm.firewall_conf)
        if os.path.exists(firewall_path):
            os.unlink(firewall_path)
        return super(TC_10_Firewall, self).tearDown()

    def test_000_defaults(self):
        fw = qubes.firewall.Firewall(self.vm, False)
        fw.load_defaults()
        self.assertEqual(fw.policy, "drop")
        self.assertEqual(fw.rules, [qubes.firewall.Rule(None, action="accept")])

    def test_001_save_load_empty(self):
        fw = qubes.firewall.Firewall(self.vm, True)
        self.assertEqual(fw.policy, "drop")
        self.assertEqual(fw.rules, [qubes.firewall.Rule(None, action="accept")])
        fw.save()
        fw.load()
        self.assertEqual(fw.policy, "drop")
        self.assertEqual(fw.rules, [qubes.firewall.Rule(None, action="accept")])

    def test_002_save_load_rules(self):
        fw = qubes.firewall.Firewall(self.vm, True)
        rules = [
            qubes.firewall.Rule(None, action="drop", proto="icmp"),
            qubes.firewall.Rule(None, action="drop", proto="tcp", dstports=80),
            qubes.firewall.Rule(
                None, action="accept", proto="udp", dstports=67
            ),
            qubes.firewall.Rule(None, action="accept", specialtarget="dns"),
        ]
        fw.rules.extend(rules)
        fw.save()
        self.assertTrue(
            os.path.exists(
                os.path.join(self.vm.dir_path, self.vm.firewall_conf)
            )
        )
        fw = qubes.firewall.Firewall(TestVM(), True)
        self.assertEqual(fw.policy, qubes.firewall.Action.drop)
        self.assertEqual(
            fw.rules, [qubes.firewall.Rule(None, action="accept")] + rules
        )

    def test_003_load_v1_unsupported(self):
        xml_txt = """<QubesFirewallRules dns="allow" icmp="allow"
        policy="deny" yumProxy="allow">
            <rule address="192.168.0.0" proto="tcp" netmask="24" port="80"/>
        </QubesFirewallRules>
        """
        with open(os.path.join("/tmp", self.vm.firewall_conf), "w") as f:
            f.write(xml_txt)
        with self.assertRaisesRegex(
            qubes.exc.QubesVMError, "Unsupported firewall.xml version: 1"
        ):
            qubes.firewall.Firewall(self.vm)

    def test_004_save_skip_expired(self):
        fw = qubes.firewall.Firewall(self.vm, True)
        rules = [
            qubes.firewall.Rule(None, action="drop", proto="icmp"),
            qubes.firewall.Rule(None, action="drop", proto="tcp", dstports=80),
            qubes.firewall.Rule(
                None,
                action="accept",
                proto="udp",
                dstports=67,
                expire=1373300257,
            ),
            qubes.firewall.Rule(None, action="accept", specialtarget="dns"),
        ]
        fw.rules = rules
        fw.save()
        rules.pop(2)
        fw = qubes.firewall.Firewall(self.vm, True)
        self.assertEqual(fw.rules, rules)

    def test_005_qdb_entries(self):
        fw = qubes.firewall.Firewall(self.vm, True)
        rules = [
            qubes.firewall.Rule(None, action="drop", proto="icmp"),
            qubes.firewall.Rule(None, action="drop", proto="tcp", dstports=80),
            qubes.firewall.Rule(None, action="accept", proto="udp"),
            qubes.firewall.Rule(None, action="accept", specialtarget="dns"),
        ]
        fw.rules = rules
        expected_qdb_entries = {
            "policy": "drop",
            "0000": "action=drop proto=icmp",
            "0001": "action=drop proto=tcp dstports=80-80",
            "0002": "action=accept proto=udp",
            "0003": "action=accept specialtarget=dns",
        }
        self.assertEqual(fw.qdb_entries(), expected_qdb_entries)

    def test_006_auto_expire_rules(self):
        asyncio.set_event_loop(self.loop)
        self.vm.app.vmm.offline_mode = False
        fw = qubes.firewall.Firewall(self.vm, True)
        self.addCleanup(fw.close)
        rules = [
            qubes.firewall.Rule(None, action="drop", proto="icmp"),
            qubes.firewall.Rule(None, action="drop", proto="tcp", dstports=80),
            qubes.firewall.Rule(
                None,
                action="accept",
                proto="udp",
                dstports=67,
                expire=int(datetime.datetime.now().timestamp()) + 5,
            ),
            qubes.firewall.Rule(None, action="accept", specialtarget="dns"),
        ]
        fw.rules = list(rules)
        fw.save()
        self.assertEqual(fw.rules, rules)
        self.loop.run_until_complete(asyncio.sleep(3))
        # still old rules should be there
        self.assertEqual(fw.rules, rules)

        rules.pop(2)
        self.loop.run_until_complete(asyncio.sleep(3))
        # expect new rules
        self.assertEqual(fw.rules, rules)

    def test_007_load_v2_empty_dsthost(self):
        xml_txt = """<firewall version="2">
            <rules>
                <rule>
                    <properties>
                        <property name="action">accept</property>
                        <property name="proto">tcp</property>
                        <property name="dstports">443</property>
                        <property name="dsthost"/>
                    </properties>
                </rule>
            </rules>
        </firewall>
        """
        with open(os.path.join("/tmp", self.vm.firewall_conf), "w") as f:
            f.write(xml_txt)
        with self.assertRaises(ValueError):
            qubes.firewall.Firewall(self.vm)


class TC_11_FirewallExpireDomainLoadAndClone(qubes.tests.QubesTestCase):
    """Expiring rules must resynchronize or schedule expiration on domain-load
    and Firewall.clone() without creating files or timers for VMs without
    expire= rules."""

    def setUp(self):
        super().setUp()
        asyncio.set_event_loop(self.loop)
        self.base_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.base_dir)
        self.store = os.path.join(self.base_dir, "qubes.xml")
        for patcher in (
            unittest.mock.patch("qubes.config.qubes_base_dir", self.base_dir),
            unittest.mock.patch.dict(
                qubes.config.system_path, {"qubes_base_dir": self.base_dir}
            ),
            unittest.mock.patch.dict(
                qubes.config.defaults["pool_configs"]["varlibqubes"],
                {"dir_path": self.base_dir},
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.app = qubes.Qubes.create_empty_store(self.store, offline_mode=True)
        self.addCleanup(self.close_app)
        self.app.default_kernel = ""
        self.app.default_netvm = None
        tpl = self.app.add_new_vm(
            "TemplateVM", name="test-template", label="red"
        )
        self.app.default_template = tpl
        self.netvm = self.app.add_new_vm(
            "AppVM",
            name="sys-netvm",
            template=tpl,
            label="red",
            provides_network=True,
        )
        self.vm = self.app.add_new_vm(
            "AppVM",
            name="app-work",
            template=tpl,
            label="red",
            netvm=self.netvm,
        )
        self.plain_vm = self.app.add_new_vm(
            "AppVM",
            name="test-plain",
            template=tpl,
            label="red",
            netvm=None,
        )
        self.comment_vm = self.app.add_new_vm(
            "AppVM",
            name="test-comment",
            template=tpl,
            label="red",
            netvm=None,
        )
        del tpl
        for qube in (self.netvm, self.vm, self.plain_vm, self.comment_vm):
            os.makedirs(qube.dir_path, exist_ok=True)
        self.comment_vm.firewall.rules = [
            qubes.firewall.Rule(
                None, action="drop", comment="will expire manually"
            )
        ]
        self.comment_vm.firewall.save()
        self.app.save()

    def close_app(self):
        if hasattr(self, "app"):
            self.app.close()
            del self.app
        for attr in ("netvm", "vm", "plain_vm", "comment_vm"):
            self.__dict__.pop(attr, None)

    def _write_firewall_xml_with_expire(self, vm, expire_ts):
        xml = f"""<firewall version="2">
  <rules>
    <rule>
      <properties>
        <property name="action">accept</property>
        <property name="expire">{int(expire_ts)}</property>
      </properties>
    </rule>
    <rule>
      <properties>
        <property name="action">drop</property>
      </properties>
    </rule>
  </rules>
</firewall>
"""
        path = os.path.join(vm.dir_path, vm.firewall_conf)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(xml)
        return path

    def _online_patches(self, qdb_spy):
        dom_mock = unittest.mock.Mock()
        dom_mock.XMLDesc.return_value = "<domain><devices/></domain>"
        dom_mock.isActive.return_value = 1
        dom_mock.state.return_value = (1, 0)
        dom_mock.ID.return_value = 1
        conn_mock = unittest.mock.Mock()
        conn_mock.lookupByID.return_value = dom_mock
        conn_mock.lookupByUUID.return_value = dom_mock
        self.addCleanup(dom_mock.reset_mock)
        self.addCleanup(conn_mock.reset_mock)
        return contextlib.ExitStack(), (
            unittest.mock.patch("qubes.app.VMMConnection.init_vmm_connection"),
            unittest.mock.patch(
                "qubes.app.VMMConnection.offline_mode",
                new_callable=unittest.mock.PropertyMock,
                return_value=False,
            ),
            unittest.mock.patch(
                "qubes.app.VMMConnection.libvirt_conn",
                new_callable=unittest.mock.PropertyMock,
                return_value=conn_mock,
            ),
            unittest.mock.patch("qubes.vm.LocalVM.start_qdb_watch"),
            unittest.mock.patch(
                "qubes.vm.qubesvm.QubesVM.is_running", return_value=True
            ),
            unittest.mock.patch(
                "qubes.vm.adminvm.AdminVM.untrusted_qdb",
                new_callable=unittest.mock.PropertyMock,
                return_value=qdb_spy,
            ),
            unittest.mock.patch(
                "qubes.vm.qubesvm.QubesVM.untrusted_qdb",
                new_callable=unittest.mock.PropertyMock,
                return_value=qdb_spy,
            ),
        )

    def test_001_already_expired_before_domain_load_reloads_on_loop(self):
        past_ts = int(datetime.datetime.now().timestamp()) - 30
        fw_path = self._write_firewall_xml_with_expire(self.vm, past_ts)
        vm_ip = str(self.vm.ip)

        qdb_writes = {}
        qdb_spy = unittest.mock.Mock()
        qdb_spy.write.side_effect = qdb_writes.__setitem__
        qdb_spy.list.return_value = []
        qdb_spy.multiread.return_value = {}
        self.addCleanup(qdb_spy.reset_mock)
        self.close_app()

        stack, patches = self._online_patches(qdb_spy)
        with stack:
            for patch_ctx in patches:
                stack.enter_context(patch_ctx)
            self.app = qubes.Qubes(self.store, offline_mode=False, lock=False)
            self.loop.run_until_complete(asyncio.sleep(0))

        base_prefix = f"/qubes-firewall/{vm_ip}/"
        vm_qdb = {
            k[len(base_prefix) :]: v
            for k, v in qdb_writes.items()
            if k.startswith(base_prefix)
        }
        self.assertEqual(vm_qdb, {"policy": "drop", "0000": "action=drop"})
        with open(fw_path, "rb") as fh:
            self.assertNotIn(b"expire", fh.read())

        plain_loaded = self.app.domains["test-plain"]
        self.assertFalse(
            os.path.exists(
                os.path.join(plain_loaded.dir_path, plain_loaded.firewall_conf)
            )
        )
        self.assertIsNone(plain_loaded.firewall._expire_timer)
        comment_loaded = self.app.domains["test-comment"]
        self.assertIsNone(comment_loaded.firewall._expire_timer)

    def test_002_future_expire_after_domain_load_without_manual_access(self):
        base_now = datetime.datetime(2026, 12, 4, 12, 0, 0)
        future_ts = int((base_now + datetime.timedelta(seconds=30)).timestamp())
        fw_path = self._write_firewall_xml_with_expire(self.vm, future_ts)
        vm_ip = str(self.vm.ip)

        qdb_writes = {}
        qdb_spy = unittest.mock.Mock()
        qdb_spy.write.side_effect = qdb_writes.__setitem__
        qdb_spy.list.return_value = []
        qdb_spy.multiread.return_value = {}
        self.addCleanup(qdb_spy.reset_mock)
        self.close_app()

        stack, patches = self._online_patches(qdb_spy)
        with stack:
            for patch_ctx in patches:
                stack.enter_context(patch_ctx)
            with unittest.mock.patch("qubes.firewall.datetime") as mock_dt:
                mock_dt.datetime.now.return_value = base_now
                mock_dt.datetime.fromtimestamp.side_effect = (
                    datetime.datetime.fromtimestamp
                )
                self.app = qubes.Qubes(
                    self.store, offline_mode=False, lock=False
                )
                self.assertEqual(qdb_writes, {})
                fw = self.app.domains["app-work"].firewall
                self.assertIsNotNone(fw._expire_timer)
                # Early wakeup before deadline (e.g. NTP backward step) does not save
                fw._on_expire_timer()
                self.assertEqual(qdb_writes, {})
                # Advance clock past expiration and fire scheduled callback
                mock_dt.datetime.now.return_value = (
                    base_now + datetime.timedelta(seconds=31)
                )
                fw._on_expire_timer()

        base_prefix = f"/qubes-firewall/{vm_ip}/"
        vm_qdb = {
            k[len(base_prefix) :]: v
            for k, v in qdb_writes.items()
            if k.startswith(base_prefix)
        }
        self.assertEqual(vm_qdb, {"policy": "drop", "0000": "action=drop"})
        with open(fw_path, "rb") as fh:
            self.assertNotIn(b"expire", fh.read())

    def test_003_clone_and_delete_schedule_and_cancel_expiration(self):
        base_now = datetime.datetime(2026, 12, 4, 12, 0, 0)
        future_ts = int((base_now + datetime.timedelta(seconds=10)).timestamp())
        src_vm = self.app.domains["app-work"]
        dst_vm = self.app.domains["test-plain"]
        events = []
        dst_vm.add_handler(
            "firewall-changed", lambda *a, **kw: events.append("changed")
        )
        with unittest.mock.patch(
            "qubes.app.VMMConnection.offline_mode",
            new_callable=unittest.mock.PropertyMock,
            return_value=False,
        ), unittest.mock.patch(
            "qubes.vm.qubesvm.QubesVM.is_running", return_value=False
        ), unittest.mock.patch(
            "qubes.vm.qubesvm.QubesVM.is_halted", return_value=True
        ), unittest.mock.patch(
            "qubes.vm.qubesvm.QubesVM.libvirt_undefine", lambda _self: None
        ), unittest.mock.patch(
            "qubes.firewall.datetime"
        ) as mock_dt:
            mock_dt.datetime.now.return_value = base_now
            mock_dt.datetime.fromtimestamp.side_effect = (
                datetime.datetime.fromtimestamp
            )
            src_vm.firewall.rules = [
                qubes.firewall.Rule(None, action="accept", expire=future_ts),
                qubes.firewall.Rule(None, action="drop"),
            ]
            dst_vm.firewall.clone(src_vm.firewall)
            self.assertIsNotNone(dst_vm.firewall._expire_timer)
            # Early wakeup without disk file keeps rule and reschedules
            dst_vm.firewall._on_expire_timer()
            self.assertEqual(len(dst_vm.firewall.rules), 2)
            # Advance clock past deadline
            mock_dt.datetime.now.return_value = base_now + datetime.timedelta(
                seconds=11
            )
            dst_vm.firewall._on_expire_timer()
            self.assertIn("changed", events)
            self.assertEqual(
                dst_vm.firewall.rules,
                [qubes.firewall.Rule(None, action="drop")],
            )

            # Deleting or removing a VM cancels any pending timer immediately
            dst_vm.firewall.rules = [
                qubes.firewall.Rule(
                    None, action="accept", expire=future_ts + 60
                ),
            ]
            dst_vm.firewall.save()
            timer = dst_vm.firewall._expire_timer
            self.assertIsNotNone(timer)
            self.loop.run_until_complete(
                dst_vm.fire_event_async("domain-remove-from-disk")
            )
            self.assertTrue(timer.cancelled())

            src_vm.firewall.rules = [
                qubes.firewall.Rule(
                    None, action="accept", expire=future_ts + 60
                ),
            ]
            src_vm.firewall.save()
            timer2 = src_vm.firewall._expire_timer
            self.assertIsNotNone(timer2)
            del self.app.domains[src_vm]
            self.assertTrue(timer2.cancelled())
            # Calling _on_expire_timer on a deleted VM is a no-op
            src_vm.firewall._on_expire_timer()
            src_vm.close()

    def test_004_closed_loop_and_malformed_expire_xml_safe(self):
        bad_xml = """<firewall version="2"><rules>
          <rule><properties>
            <property name="action">accept</property>
            <property name="expire">not_an_int</property>
          </properties></rule>
        </rules></firewall>"""
        fw_path = os.path.join(self.vm.dir_path, self.vm.firewall_conf)
        with open(fw_path, "w", encoding="utf-8") as fh:
            fh.write(bad_xml)
        self.close_app()

        qdb_spy = unittest.mock.Mock()
        qdb_spy.list.return_value = []
        qdb_spy.multiread.return_value = {}
        self.addCleanup(qdb_spy.reset_mock)

        stack, patches = self._online_patches(qdb_spy)
        with stack:
            for patch_ctx in patches:
                stack.enter_context(patch_ctx)
            self.app = qubes.Qubes(self.store, offline_mode=False, lock=False)
            self.assertIn("app-work", self.app.domains)
            # Error in _on_expire_timer logs warning instead of raising
            comment_vm = self.app.domains["test-comment"]
            fw_ok = comment_vm.firewall
            with open(
                os.path.join(comment_vm.dir_path, comment_vm.firewall_conf),
                "w",
                encoding="utf-8",
            ) as fh:
                fh.write(bad_xml)
            fw_ok._on_expire_timer()
            del fw_ok, comment_vm

        # Closed or absent event loop returns cleanly from _schedule_expire
        closed_loop = asyncio.new_event_loop()
        closed_loop.close()
        test_vm = TestVM()
        test_vm.app.vmm.offline_mode = False
        fw = qubes.firewall.Firewall(test_vm, False)
        fw.rules = [
            qubes.firewall.Rule(
                None,
                action="accept",
                expire=int(datetime.datetime.now().timestamp()) + 60,
            )
        ]
        future_dt = datetime.datetime.now() + datetime.timedelta(seconds=60)
        with unittest.mock.patch(
            "asyncio.get_event_loop", return_value=closed_loop
        ):
            fw._schedule_expire(future_dt)
            self.assertIsNone(fw._expire_timer)
        with unittest.mock.patch(
            "asyncio.get_event_loop", side_effect=RuntimeError
        ):
            fw._schedule_expire(future_dt)
            self.assertIsNone(fw._expire_timer)

    def test_005_expire_reschedules_after_error(self):
        # pylint: disable=protected-access
        now = int(datetime.datetime.now().timestamp())
        past = now - 10
        future = now + 300

        # In-memory-only VM (no firewall.xml): if firewall-changed raises,
        # remaining future rules must still keep their expiration timer.
        test_vm = TestVM()
        test_vm.app.vmm.offline_mode = False
        test_vm.app.domains = [test_vm]
        fw = qubes.firewall.Firewall(test_vm, False)
        fw.rules = [
            qubes.firewall.Rule(None, action="accept", expire=past),
            qubes.firewall.Rule(None, action="accept", expire=future),
        ]
        with unittest.mock.patch.object(
            test_vm,
            "fire_event",
            side_effect=qubes.exc.QubesException("handler error"),
        ):
            fw._on_expire_timer()
        self.assertIsNotNone(fw._expire_timer)
        fw.close()

        # On-disk VM (firewall.xml present): if save() raises before its
        # finally block, remaining future rules must still be rescheduled.
        fw.rules = [qubes.firewall.Rule(None, action="accept", expire=future)]
        fw.save()
        fw.close()
        with unittest.mock.patch.object(
            fw,
            "_load_rules",
            side_effect=lambda: setattr(
                fw,
                "rules",
                [
                    qubes.firewall.Rule(None, action="accept", expire=past),
                    qubes.firewall.Rule(None, action="accept", expire=future),
                ],
            ),
        ), unittest.mock.patch.object(
            fw,
            "save",
            side_effect=qubes.exc.QubesException("disk full"),
        ):
            fw._on_expire_timer()
        self.assertIsNotNone(fw._expire_timer)
        fw.close()

    def test_006_expire_rules_returns_status_and_nearest(self):
        # pylint: disable=protected-access
        base_now = datetime.datetime(2026, 12, 4, 12, 0, 0)
        past = int((base_now - datetime.timedelta(seconds=10)).timestamp())
        soon = int((base_now + datetime.timedelta(seconds=30)).timestamp())
        later = int((base_now + datetime.timedelta(seconds=120)).timestamp())

        test_vm = TestVM()
        fw = qubes.firewall.Firewall(test_vm, False)
        fw.rules = [
            qubes.firewall.Rule(None, action="accept", expire=later),
            qubes.firewall.Rule(None, action="accept", expire=past),
            qubes.firewall.Rule(None, action="accept", expire=soon),
            qubes.firewall.Rule(None, action="drop"),
        ]
        with unittest.mock.patch("qubes.firewall.datetime") as mock_dt:
            mock_dt.datetime.now.return_value = base_now
            mock_dt.datetime.fromtimestamp.side_effect = (
                datetime.datetime.fromtimestamp
            )
            expired, nearest = fw._expire_rules()
            self.assertTrue(expired)
            self.assertEqual(nearest, datetime.datetime.fromtimestamp(soon))
            self.assertEqual(len(fw.rules), 3)
            # Second call with nothing expired leaves rules untouched
            expired2, nearest2 = fw._expire_rules()
            self.assertFalse(expired2)
            self.assertEqual(nearest2, datetime.datetime.fromtimestamp(soon))
