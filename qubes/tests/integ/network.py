#
# The Qubes OS Project, https://www.qubes-os.org/
#
# Copyright (C) 2015-2020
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
import contextlib
from shutil import which

import asyncio
import subprocess
import sys
import time
import unittest

import qubes.tests
import qubes.firewall
import qubes.vm.qubesvm
import qubes.vm.appvm


# noinspection PyAttributeOutsideInit,PyPep8Naming
@qubes.tests.skipIfTemplate("whonix")
class VmNetworkingMixin:
    test_ip = "192.168.123.45"
    test_name = "test.example.com"

    ping_cmd = "ping -W 1 -n -c 1 {target}"
    ping_ip = ping_cmd.format(target=test_ip)
    ping_name = ping_cmd.format(target=test_name)
    ping_deadline_cmd = (
        "i=0;"
        "while test $i -le 10; do "
        "  if ping -w 2 -n -c 1 {target}; then exit 0; fi;"
        "  i=$((i+1)); sleep 1; "
        "done; exit 4"
    )
    ping_deadline_ip = ping_deadline_cmd.format(target=test_ip)
    ping_deadline_name = ping_deadline_cmd.format(target=test_name)

    # filled by load_tests
    template = None

    def run_cmd(self, vm, cmd, user="root", timeout=1 << 62):
        """Run a command *cmd* in a *vm* as *user*. Return its exit code.
        :type self: qubes.tests.SystemTestCase | VmNetworkingMixin
        :param qubes.vm.qubesvm.QubesVM vm: VM object to run command in
        :param str cmd: command to execute
        :param std user: user to execute command as
        :return int: command exit code
        """
        try:
            self.loop.run_until_complete(
                asyncio.wait_for(vm.run_for_stdio(cmd, user=user), timeout)
            )
        except subprocess.CalledProcessError as e:
            self.log.critical(
                "Command failed on {}: {}: stdout: {}: stderr: {}".format(
                    vm.name, cmd, e.stdout, e.stderr
                )
            )
            return e.returncode
        return 0

    def setUp(self):
        """
        :type self: qubes.tests.SystemTestCase | VmNetworkingMixin
        """
        super().setUp()
        if self.template.startswith("whonix-"):
            self.skipTest(
                "Test not supported here - Whonix uses its own "
                "firewall settings"
            )
        self.init_default_template(self.template)
        self.testnetvm = self.app.add_new_vm(
            qubes.vm.appvm.AppVM, name=self.make_vm_name("netvm1"), label="red"
        )
        self.testnetvm2 = self.app.add_new_vm(
            qubes.vm.appvm.AppVM, name=self.make_vm_name("netvm2"), label="red"
        )
        self.netvms = [self.testnetvm, self.testnetvm2]
        for qube in self.netvms:
            self.loop.run_until_complete(qube.create_on_disk())
            qube.provides_network = True
            qube.netvm = None
            # avoid races with NetworkManager, self.configure_netvm() configures
            # everything directly
            qube.features["service.network-manager"] = False
        self.testvm1 = self.app.add_new_vm(
            qubes.vm.appvm.AppVM, name=self.make_vm_name("vm1"), label="red"
        )
        self.loop.run_until_complete(self.testvm1.create_on_disk())
        self.testvm1.netvm = self.testnetvm
        self.app.save()

        self.configure_netvm()

    def _run_cmd_and_log_output(self, vm, cmd):
        """Used in tearDown to collect more info"""
        if not vm.is_running():
            return
        try:
            if vm.klass == "AdminVM":
                proc = subprocess.run(
                    cmd, capture_output=True, check=True, shell=True
                )
                stdout = proc.stdout
            else:
                stdout, _ = self.loop.run_until_complete(
                    vm.run_for_stdio(cmd, user="root", stderr=subprocess.STDOUT)
                )
        except subprocess.CalledProcessError as e:
            stdout = getattr(e, "stdout", str(e))
        self.log.critical("{}: {}: {}".format(vm.name, cmd, stdout))

    def tearDown(self):
        # collect more info on failure
        if not self.success():
            for vm in (
                *self.netvms,
                self.testvm1,
                getattr(self, "proxy", None),
            ):
                if vm is None:
                    continue
                self._run_cmd_and_log_output(vm, "ip a")
                self._run_cmd_and_log_output(vm, "ip r")
                self._run_cmd_and_log_output(vm, "iptables -vnL")
                self._run_cmd_and_log_output(vm, "iptables -vnL -t nat")
                self._run_cmd_and_log_output(
                    vm, "nft list table qubes-firewall"
                )
                self._run_cmd_and_log_output(vm, "nft list ruleset")
                self._run_cmd_and_log_output(
                    vm, "systemctl --no-pager status qubes-firewall"
                )
                self._run_cmd_and_log_output(
                    vm, "systemctl --no-pager status qubes-iptables"
                )
                self._run_cmd_and_log_output(
                    vm, "systemctl --no-pager status xendriverdomain"
                )
                self._run_cmd_and_log_output(
                    vm, "journalctl --no-pager --since '30 seconds ago'"
                )
                self._run_cmd_and_log_output(
                    vm, "cat /var/log/xen/xen-hotplug.log"
                )
            self._run_cmd_and_log_output(self.app.domains[0], "xl list")
        del self.netvms
        super().tearDown()

    def configure_netvm(self, netvms: list = None):
        """
        :type self: qubes.tests.SystemTestCase | VmNetworkingMixin

        :param list netvms: Use specified netvms or self.netvms.
        """

        def run_netvm_cmd(qube, cmd):
            try:
                self.loop.run_until_complete(
                    qube.run_for_stdio(cmd, user="root")
                )
            except subprocess.CalledProcessError as e:
                self.fail(
                    "Command failed on %s: '%s': stdout: %s: stderr: %s"
                    % (qube, cmd, e.stdout.decode(), e.stderr.decode())
                )

        if not netvms:
            netvms = self.netvms
        for qube in netvms:
            if not qube.is_running():
                self.loop.run_until_complete(self.start_vm(qube))
            # Ensure that dnsmasq is installed:
            try:
                self.loop.run_until_complete(
                    qube.run_for_stdio("dnsmasq --version", user="root")
                )
            except subprocess.CalledProcessError:
                self.skipTest("dnsmasq not installed")

            run_netvm_cmd(qube, "ip link add test0 type dummy")
            run_netvm_cmd(qube, "ip link set test0 up")
            run_netvm_cmd(
                qube, "ip addr add {}/24 dev test0".format(self.test_ip)
            )
            run_netvm_cmd(
                qube,
                "nft add ip qubes custom-input ip daddr {} accept".format(
                    self.test_ip
                ),
            )
            # ignore failure
            self.run_cmd(qube, "while pkill dnsmasq; do sleep 1; done")
            run_netvm_cmd(
                qube,
                "dnsmasq -a {ip} -A /{name}/{ip} -i test0 -z".format(
                    ip=self.test_ip, name=self.test_name
                ),
            )
            cmd = "rm -f /etc/resolv.conf && echo nameserver"
            run_netvm_cmd(
                qube,
                "{} {} > /etc/resolv.conf".format(cmd, self.test_ip),
            )
            run_netvm_cmd(qube, "systemctl try-restart systemd-resolved || :")
            run_netvm_cmd(qube, "/usr/lib/qubes/qubes-setup-dnat-to-ns")

    def test_000_simple_networking(self):
        """
        :type self: qubes.tests.SystemTestCase | VmNetworkingMixin
        """
        self.loop.run_until_complete(self.start_vm(self.testvm1))
        self.assertEqual(self.run_cmd(self.testvm1, self.ping_ip), 0)
        self.assertEqual(self.run_cmd(self.testvm1, self.ping_name), 0)

    def _networking_paused_from_none_to_existent(
        self, ip, name, ip_deadline, name_deadline
    ):
        test = "netvm=none -> netvm=something"
        self.log.critical(test)
        print(test)
        self.testvm1.netvm = None
        self.loop.run_until_complete(self.start_vm(self.testvm1))
        self.loop.run_until_complete(self.testvm1.pause())
        self.testvm1.netvm = self.testnetvm
        self.assertEqual(
            self.testvm1.features.get("deferred-netvm-original", None), ""
        )
        self.loop.run_until_complete(self.testvm1.unpause())
        self._run_cmd_and_log_output(self.testvm1, ip_deadline)
        self._run_cmd_and_log_output(self.testvm1, name_deadline)
        self.assertEqual(
            self.run_cmd(self.testvm1, ip),
            0,
            "Ping by IP on " + test + " failed",
        )
        self.assertEqual(
            self.run_cmd(self.testvm1, name),
            0,
            "Ping by name on " + test + " failed",
        )
        self.assertIsNone(
            self.testvm1.features.get("deferred-netvm-original", None)
        )
        self.shutdown_and_wait(self.testvm1)

    def _networking_paused_from_existent_to_none(
        self, ip, name, ip_deadline, name_deadline
    ):
        # pylint: disable=unused-argument
        test = "netvm=something -> netvm=none"
        self.log.critical(test)
        print(test)
        self.loop.run_until_complete(self.start_vm(self.testvm1))
        self.loop.run_until_complete(self.testvm1.pause())
        self.testvm1.netvm = None
        self.assertEqual(
            self.testvm1.features.get("deferred-netvm-original", None),
            self.testnetvm.name,
        )
        self.loop.run_until_complete(self.testvm1.unpause())
        self.assertNotEqual(
            self.run_cmd(self.testvm1, ip),
            0,
            "Ping by IP on " + test + " succeeded but should have failed",
        )
        self.assertNotEqual(
            self.run_cmd(self.testvm1, name),
            0,
            "Ping by name on " + test + " succeeded but should have failed",
        )
        self.assertIsNone(
            self.testvm1.features.get("deferred-netvm-original", None)
        )
        self.shutdown_and_wait(self.testvm1)

    def _networking_paused_change_shutdown_old(
        self, ip, name, ip_deadline, name_deadline
    ):
        test = "netvm=something -> netvm=something (shutdown old)"
        self.log.critical(test)
        print(test)
        self.testvm1.netvm = self.testnetvm2
        self.loop.run_until_complete(self.start_vm(self.testvm1))
        self.loop.run_until_complete(self.testvm1.pause())
        self.testvm1.netvm = self.testnetvm
        self.assertEqual(
            self.testvm1.features.get("deferred-netvm-original", None),
            self.testnetvm2.name,
        )
        self.shutdown_and_wait(self.testnetvm2)
        self.loop.run_until_complete(self.testvm1.unpause())
        self._run_cmd_and_log_output(self.testvm1, ip_deadline)
        self._run_cmd_and_log_output(self.testvm1, name_deadline)
        self.assertEqual(
            self.run_cmd(self.testvm1, ip),
            0,
            "Ping by IP on " + test + " failed",
        )
        self.assertEqual(
            self.run_cmd(self.testvm1, name),
            0,
            "Ping by name on " + test + " failed",
        )
        self.assertIsNone(
            self.testvm1.features.get("deferred-netvm-original", None)
        )
        self.shutdown_and_wait(self.testvm1)

    def _networking_paused_change_purge_old(
        self, ip, name, ip_deadline, name_deadline
    ):
        test = "netvm=something -> netvm=something (purge old)"
        self.log.critical(test)
        print(test)
        self.testvm1.netvm = self.testnetvm2
        self.loop.run_until_complete(self.start_vm(self.testvm1))
        self.loop.run_until_complete(self.start_vm(self.testnetvm2))
        self.loop.run_until_complete(self.testvm1.pause())
        self.testvm1.netvm = self.testnetvm
        self.assertEqual(
            self.testvm1.features.get("deferred-netvm-original", None),
            self.testnetvm2.name,
        )
        self.loop.run_until_complete(self.testnetvm2.kill())
        del self.app.domains[self.testnetvm2]
        self.loop.run_until_complete(self.testnetvm2.remove_from_disk())
        self.app.save()
        self.testnetvm2 = None
        self.loop.run_until_complete(self.testvm1.unpause())
        self._run_cmd_and_log_output(self.testvm1, ip_deadline)
        self._run_cmd_and_log_output(self.testvm1, name_deadline)
        self.assertEqual(
            self.run_cmd(self.testvm1, ip),
            0,
            "Ping by IP on " + test + " failed",
        )
        self.assertEqual(
            self.run_cmd(self.testvm1, name),
            0,
            "Ping by name on " + test + " failed",
        )
        self.assertIsNone(
            self.testvm1.features.get("deferred-netvm-original", None)
        )
        self.shutdown_and_wait(self.testvm1)

    def _networking_paused_restart_netvm(
        self, ip, name, ip_deadline, name_deadline
    ):
        test = "restart netvm and unpause client"
        self.log.critical(test)
        print(test)
        self.testvm1.netvm = self.testnetvm
        self.loop.run_until_complete(self.start_vm(self.testvm1))
        self.loop.run_until_complete(self.testvm1.pause())
        self.shutdown_and_wait(self.testnetvm, force=True)
        self.assertEqual(
            self.testvm1.features.get("deferred-netvm-original", None),
            self.testnetvm.name,
        )
        self.loop.run_until_complete(self.start_vm(self.testnetvm))
        self.configure_netvm([self.testnetvm])
        self.loop.run_until_complete(self.testvm1.unpause())
        self._run_cmd_and_log_output(self.testvm1, ip_deadline)
        self._run_cmd_and_log_output(self.testvm1, name_deadline)
        self.assertEqual(
            self.run_cmd(self.testvm1, ip),
            0,
            "Ping by IP on " + test + " failed",
        )
        self.assertEqual(
            self.run_cmd(self.testvm1, name),
            0,
            "Ping by name on " + test + " failed",
        )
        self.assertIsNone(
            self.testvm1.features.get("deferred-netvm-original", None)
        )
        self.shutdown_and_wait(self.testvm1)

    def _networking_paused_shutdown_netvm(
        self, ip, name, ip_deadline, name_deadline
    ):
        test = "shutdown netvm and unpause client"
        self.log.critical(test)
        print(test)
        self.testvm1.netvm = self.testnetvm
        self.loop.run_until_complete(self.start_vm(self.testvm1))
        self.loop.run_until_complete(self.testvm1.pause())
        self.shutdown_and_wait(self.testnetvm, force=True)
        self.assertEqual(
            self.testvm1.features.get("deferred-netvm-original", None),
            self.testnetvm.name,
        )
        self.loop.run_until_complete(self.testvm1.unpause())
        self.configure_netvm([self.testnetvm])
        self._run_cmd_and_log_output(self.testvm1, ip_deadline)
        self._run_cmd_and_log_output(self.testvm1, name_deadline)
        self.assertEqual(
            self.run_cmd(self.testvm1, ip),
            0,
            "Ping by IP on " + test + " failed",
        )
        self.assertEqual(
            self.run_cmd(self.testvm1, name),
            0,
            "Ping by name on " + test + " failed",
        )
        self.assertIsNone(
            self.testvm1.features.get("deferred-netvm-original", None)
        )
        self.shutdown_and_wait(self.testvm1)

    def test_001_simple_networking_paused_from_none_to_existent(self):
        """
        :type self: qubes.tests.SystemTestCase | VmNetworkingMixin
        """
        self._networking_paused_from_none_to_existent(
            self.ping_ip,
            self.ping_name,
            self.ping_deadline_ip,
            self.ping_deadline_name,
        )

    def test_001_simple_networking_paused_from_existent_to_none(self):
        """
        :type self: qubes.tests.SystemTestCase | VmNetworkingMixin
        """
        self._networking_paused_from_existent_to_none(
            self.ping_ip,
            self.ping_name,
            self.ping_deadline_ip,
            self.ping_deadline_name,
        )

    def test_001_simple_networking_paused_change_shutdown_old(self):
        """
        :type self: qubes.tests.SystemTestCase | VmNetworkingMixin
        """
        self._networking_paused_change_shutdown_old(
            self.ping_ip,
            self.ping_name,
            self.ping_deadline_ip,
            self.ping_deadline_name,
        )

    def test_001_simple_networking_paused_change_purge_old(self):
        """
        :type self: qubes.tests.SystemTestCase | VmNetworkingMixin
        """
        self._networking_paused_change_purge_old(
            self.ping_ip,
            self.ping_name,
            self.ping_deadline_ip,
            self.ping_deadline_name,
        )

    def test_001_simple_networking_paused_restart_netvm(self):
        """
        :type self: qubes.tests.SystemTestCase | VmNetworkingMixin
        """
        self._networking_paused_restart_netvm(
            self.ping_ip,
            self.ping_name,
            self.ping_deadline_ip,
            self.ping_deadline_name,
        )

    def test_001_simple_networking_paused_shutdown_netvm(self):
        """
        :type self: qubes.tests.SystemTestCase | VmNetworkingMixin
        """
        self._networking_paused_shutdown_netvm(
            self.ping_ip,
            self.ping_name,
            self.ping_deadline_ip,
            self.ping_deadline_name,
        )

    def test_010_simple_proxyvm(self):
        """
        :type self: qubes.tests.SystemTestCase | VmNetworkingMixin
        """
        self.proxy = self.app.add_new_vm(
            qubes.vm.appvm.AppVM, name=self.make_vm_name("proxy"), label="red"
        )
        self.proxy.provides_network = True
        self.proxy.netvm = self.testnetvm
        self.loop.run_until_complete(self.proxy.create_on_disk())
        self.testvm1.netvm = self.proxy
        self.app.save()

        self.loop.run_until_complete(self.start_vm(self.testvm1))
        self.assertTrue(self.proxy.is_running())
        self.assertEqual(
            self.run_cmd(self.proxy, self.ping_ip),
            0,
            "Ping by IP from ProxyVM failed",
        )
        self.assertEqual(
            self.run_cmd(self.proxy, self.ping_name),
            0,
            "Ping by name from ProxyVM failed",
        )
        self.assertEqual(
            self.run_cmd(self.testvm1, self.ping_ip),
            0,
            "Ping by IP from AppVM failed",
        )
        self.assertEqual(
            self.run_cmd(self.testvm1, self.ping_name),
            0,
            "Ping by IP from AppVM failed",
        )

        self.proxy.netvm = None
        for qube in self.netvms:
            self.shutdown_and_wait(qube)
        # change IP to test if all info is updated, especially DNS redirect
        self.test_ip = "192.168.45.123"
        self.ping_ip = self.ping_cmd.format(target=self.test_ip)
        self.configure_netvm()
        self.proxy.netvm = self.testnetvm
        self.loop.run_until_complete(asyncio.sleep(1))

        self.assertEqual(
            self.run_cmd(self.proxy, self.ping_ip),
            0,
            "Ping by IP from ProxyVM failed (after switch)",
        )
        self.assertEqual(
            self.run_cmd(self.proxy, self.ping_name),
            0,
            "Ping by name from ProxyVM failed (after switch)",
        )
        self.assertEqual(
            self.run_cmd(self.testvm1, self.ping_ip),
            0,
            "Ping by IP from AppVM failed (after switch)",
        )
        self.assertEqual(
            self.run_cmd(self.testvm1, self.ping_name),
            0,
            "Ping by IP from AppVM failed (after switch)",
        )

    @qubes.tests.expectedFailureIfTemplate("debian-7")
    @unittest.skipUnless(which("xdotool"), "xdotool not installed")
    def test_020_simple_proxyvm_nm(self):
        """
        :type self: qubes.tests.SystemTestCase | VmNetworkingMixin
        """
        self.proxy = self.app.add_new_vm(
            qubes.vm.appvm.AppVM, name=self.make_vm_name("proxy"), label="red"
        )
        self.proxy.provides_network = True
        self.loop.run_until_complete(self.proxy.create_on_disk())
        self.proxy.netvm = self.testnetvm
        self.proxy.features["service.network-manager"] = True
        self.testvm1.netvm = self.proxy
        self.app.save()

        self.loop.run_until_complete(self.start_vm(self.testvm1))
        self.assertTrue(self.proxy.is_running())
        self.assertEqual(
            self.run_cmd(self.testvm1, self.ping_ip), 0, "Ping by IP failed"
        )
        self.assertEqual(
            self.run_cmd(self.testvm1, self.ping_name), 0, "Ping by name failed"
        )

        # reconnect to make sure that device was configured by NM
        self.assertEqual(
            self.run_cmd(
                self.proxy, "nmcli device disconnect eth0", user="user"
            ),
            0,
            "Failed to disconnect eth0 using nmcli",
        )

        self.assertNotEqual(
            self.run_cmd(self.testvm1, self.ping_ip),
            0,
            "Network should be disabled, but apparently it isn't",
        )
        self.assertEqual(
            self.run_cmd(
                self.proxy,
                'nmcli connection up "VM uplink eth0" ifname eth0',
                user="user",
            ),
            0,
            "Failed to connect eth0 using nmcli",
        )
        self.assertEqual(
            self.run_cmd(self.proxy, "nm-online", user="user"),
            0,
            "Failed to wait for NM connection",
        )

        # check for nm-applet presence
        self.assertEqual(
            subprocess.call(
                [
                    "xdotool",
                    "search",
                    "--class",
                    "{}:nm-applet".format(self.proxy.name),
                ],
                stdout=subprocess.DEVNULL,
            ),
            0,
            "nm-applet window not found",
        )
        self.assertEqual(
            self.run_cmd(self.testvm1, self.ping_ip),
            0,
            "Ping by IP failed (after NM reconnection",
        )
        self.assertEqual(
            self.run_cmd(self.testvm1, self.ping_name),
            0,
            "Ping by name failed (after NM reconnection)",
        )

    def test_030_firewallvm_firewall(self):
        """
        :type self: qubes.tests.SystemTestCase | VmNetworkingMixin
        """
        self.proxy = self.app.add_new_vm(
            qubes.vm.appvm.AppVM, name=self.make_vm_name("proxy"), label="red"
        )
        self.proxy.provides_network = True
        self.loop.run_until_complete(self.proxy.create_on_disk())
        self.proxy.netvm = self.testnetvm
        self.testvm1.netvm = self.proxy
        self.app.save()

        # block all for first

        self.testvm1.firewall.rules = [qubes.firewall.Rule(action="drop")]
        self.testvm1.firewall.save()
        self.loop.run_until_complete(self.start_vm(self.testvm1))
        self.assertTrue(self.proxy.is_running())

        server = self.loop.run_until_complete(
            self.testnetvm.run("socat TCP-LISTEN:1234,fork EXEC:/bin/uname")
        )

        try:
            self.assertEqual(
                self.run_cmd(self.proxy, self.ping_ip),
                0,
                "Ping by IP from ProxyVM failed",
            )
            self.assertEqual(
                self.run_cmd(self.proxy, self.ping_name),
                0,
                "Ping by name from ProxyVM failed",
            )
            self.assertNotEqual(
                self.run_cmd(self.testvm1, self.ping_ip),
                0,
                "Ping by IP should be blocked",
            )

            client_cmd = "socat TCP:{}:1234 -".format(self.test_ip)
            self.assertNotEqual(
                self.run_cmd(self.testvm1, client_cmd),
                0,
                "TCP connection should be blocked",
            )

            # block all except ICMP

            self.testvm1.firewall.rules = [
                qubes.firewall.Rule(None, action="accept", proto="icmp")
            ]
            self.testvm1.firewall.save()
            # Ugly hack b/c there is no feedback when the rules are actually
            # applied
            time.sleep(3)
            self.assertEqual(
                self.run_cmd(self.testvm1, self.ping_ip),
                0,
                "Ping by IP failed (should be allowed now)",
            )
            self.assertNotEqual(
                self.run_cmd(self.testvm1, self.ping_name),
                0,
                "Ping by name should be blocked",
            )

            # all TCP still blocked

            self.testvm1.firewall.rules = [
                qubes.firewall.Rule(None, action="accept", proto="icmp"),
                qubes.firewall.Rule(None, action="accept", specialtarget="dns"),
            ]
            self.testvm1.firewall.save()
            # Ugly hack b/c there is no feedback when the rules are actually
            # applied
            time.sleep(3)
            self.assertEqual(
                self.run_cmd(self.testvm1, self.ping_name),
                0,
                "Ping by name failed (should be allowed now)",
            )
            self.assertNotEqual(
                self.run_cmd(self.testvm1, client_cmd),
                0,
                "TCP connection should be blocked",
            )

            # block all except target

            self.testvm1.firewall.rules = [
                qubes.firewall.Rule(
                    None,
                    action="accept",
                    dsthost=self.test_ip,
                    proto="tcp",
                    dstports=1234,
                ),
            ]
            self.testvm1.firewall.save()

            # Ugly hack b/c there is no feedback when the rules are actually
            # applied
            time.sleep(3)
            self.assertEqual(
                self.run_cmd(self.testvm1, client_cmd),
                0,
                "TCP connection failed (should be allowed now)",
            )

            # allow all except target

            self.testvm1.firewall.rules = [
                qubes.firewall.Rule(
                    None,
                    action="drop",
                    dsthost=self.test_ip,
                    proto="tcp",
                    dstports=1234,
                ),
                qubes.firewall.Rule(action="accept"),
            ]
            self.testvm1.firewall.save()

            # Ugly hack b/c there is no feedback when the rules are actually
            # applied
            time.sleep(3)
            self.assertNotEqual(
                self.run_cmd(self.testvm1, client_cmd),
                0,
                "TCP connection should be blocked",
            )
        finally:
            server.terminate()
            self.loop.run_until_complete(server.wait())

    def test_031_firewall_dynamic_block(self):
        """
        :type self: qubes.tests.SystemTestCase | VmNetworkingMixin
        """
        self.proxy = self.app.add_new_vm(
            qubes.vm.appvm.AppVM, name=self.make_vm_name("proxy"), label="red"
        )
        self.proxy.provides_network = True
        self.loop.run_until_complete(self.proxy.create_on_disk())
        self.proxy.netvm = self.testnetvm
        self.testvm1.netvm = self.proxy
        self.app.save()

        # start with default (allow all)
        self.loop.run_until_complete(self.start_vm(self.testvm1))
        self.assertTrue(self.proxy.is_running())

        server1 = self.loop.run_until_complete(
            self.testnetvm.run(
                "socat -u TCP-LISTEN:1234 -", stdout=subprocess.PIPE
            )
        )
        server2 = self.loop.run_until_complete(
            self.testnetvm.run(
                "socat -u TCP-LISTEN:4321 -", stdout=subprocess.PIPE
            )
        )

        client1 = None
        client2 = None
        try:
            self.assertEqual(
                self.run_cmd(self.testvm1, self.ping_ip), 0, "Ping by IP failed"
            )

            client_cmd = "socat -u - TCP:{}:1234".format(self.test_ip)
            client1 = self.loop.run_until_complete(
                self.testvm1.run(client_cmd, stdin=subprocess.PIPE)
            )
            client1.stdin.write(b"should-allow\n")
            self.loop.run_until_complete(client1.stdin.drain())
            client_cmd = "socat -u - TCP:{}:4321".format(self.test_ip)
            client2 = self.loop.run_until_complete(
                self.testvm1.run(client_cmd, stdin=subprocess.PIPE)
            )
            client2.stdin.write(b"should-allow\n")
            self.loop.run_until_complete(client2.stdin.drain())

            # check if that worked
            stdout = self.loop.run_until_complete(
                asyncio.wait_for(
                    server1.stdout.read(len(b"should-allow\n")), 10
                )
            )
            self.assertEqual(stdout, b"should-allow\n")
            stdout = self.loop.run_until_complete(
                asyncio.wait_for(
                    server2.stdout.read(len(b"should-allow\n")), 10
                )
            )
            self.assertEqual(stdout, b"should-allow\n")

            # block the port 1234
            self.testvm1.firewall.rules = [
                qubes.firewall.Rule(action="drop", proto="tcp", dstports=1234),
                qubes.firewall.Rule(action="accept"),
            ]
            self.testvm1.firewall.save()
            # Ugly hack b/c there is no feedback when the rules are actually
            # applied
            self.loop.run_until_complete(asyncio.sleep(3))

            # now should be blocked
            client1.stdin.write(b"should-block\n")
            with contextlib.suppress(ConnectionResetError):
                self.loop.run_until_complete(client1.stdin.drain())

            # other should be allowed
            self.loop.run_until_complete(client2.communicate(b"should-allow\n"))

            # it won't terminate on its own, as FIN is firewalled-off
            server1.terminate()
            stdout, _ = self.loop.run_until_complete(server1.communicate())
            self.assertEqual(stdout, b"")

            stdout, _ = self.loop.run_until_complete(server2.communicate())
            self.assertEqual(stdout, b"should-allow\n")
        finally:
            if server1.returncode is None:
                server1.terminate()
                self.loop.run_until_complete(server1.wait())
            if server2.returncode is None:
                server2.terminate()
                self.loop.run_until_complete(server2.wait())
            if client1 and client1.returncode is None:
                client1.terminate()
                self.loop.run_until_complete(client1.wait())
            if client2 and client2.returncode is None:
                client2.terminate()
                self.loop.run_until_complete(client2.wait())

    def test_040_inter_vm(self):
        """
        :type self: qubes.tests.SystemTestCase | VmNetworkingMixin
        """
        self.proxy = self.app.add_new_vm(
            qubes.vm.appvm.AppVM, name=self.make_vm_name("proxy"), label="red"
        )
        self.loop.run_until_complete(self.proxy.create_on_disk())
        self.proxy.provides_network = True
        self.proxy.netvm = self.testnetvm
        self.testvm1.netvm = self.proxy

        self.testvm2 = self.app.add_new_vm(
            qubes.vm.appvm.AppVM, name=self.make_vm_name("vm2"), label="red"
        )
        self.loop.run_until_complete(self.testvm2.create_on_disk())
        self.testvm2.netvm = self.proxy
        self.app.save()

        self.loop.run_until_complete(
            asyncio.gather(
                self.start_vm(self.testvm1), self.start_vm(self.testvm2)
            )
        )

        self.assertNotEqual(
            self.run_cmd(
                self.testvm1, self.ping_cmd.format(target=self.testvm2.ip)
            ),
            0,
        )

        self.testvm2.netvm = self.testnetvm

        self.assertNotEqual(
            self.run_cmd(
                self.testvm1, self.ping_cmd.format(target=self.testvm2.ip)
            ),
            0,
        )
        self.assertNotEqual(
            self.run_cmd(
                self.testvm2, self.ping_cmd.format(target=self.testvm1.ip)
            ),
            0,
        )

        self.testvm1.netvm = self.testnetvm

        self.assertNotEqual(
            self.run_cmd(
                self.testvm1, self.ping_cmd.format(target=self.testvm2.ip)
            ),
            0,
        )
        self.assertNotEqual(
            self.run_cmd(
                self.testvm2, self.ping_cmd.format(target=self.testvm1.ip)
            ),
            0,
        )

    def test_050_spoof_ip(self):
        """Test if VM IP spoofing is blocked

        :type self: qubes.tests.SystemTestCase | VmNetworkingMixin
        """
        self.loop.run_until_complete(self.start_vm(self.testvm1))

        self.assertEqual(self.run_cmd(self.testvm1, self.ping_ip), 0)

        iptables = False
        cmd = "nft add ip qubes custom-input ip saddr {} counter".format(
            self.testvm1.ip
        )
        retcode = self.run_cmd(self.testnetvm, cmd)
        if retcode == 127:
            self.assertEqual(
                self.run_cmd(
                    self.testnetvm,
                    "iptables -I INPUT -i vif+ ! -s {} -p icmp -j LOG".format(
                        self.testvm1.ip
                    ),
                ),
                0,
            )
            iptables = True
        elif retcode != 0:
            raise AssertionError("{} failed with: {}".format(cmd, retcode))
        self.loop.run_until_complete(
            self.testvm1.run_for_stdio(
                "ip addr flush dev eth0 && "
                "ip addr add 10.137.1.128/24 dev eth0 && "
                "ip route add default dev eth0",
                user="root",
            )
        )
        self.assertNotEqual(
            self.run_cmd(self.testvm1, self.ping_ip),
            0,
            "Spoofed ping should be blocked",
        )
        if iptables:
            try:
                output, _ = self.loop.run_until_complete(
                    self.testnetvm.run_for_stdio(
                        "iptables -nxvL INPUT", user="root"
                    )
                )
            except subprocess.CalledProcessError:
                self.fail("iptables -nxvL INPUT failed")
            index = 0
            line = 2
        else:
            try:
                output, _ = self.loop.run_until_complete(
                    self.testnetvm.run_for_stdio(
                        "nft list chain qubes custom-input", user="root"
                    )
                )
            except subprocess.CalledProcessError:
                self.fail("nft list chain qubes custom-input")
            # ... packets 0 bytes 0
            line = 3
            index = -3

        output = output.decode().splitlines()
        packets = output[line].lstrip().split()[index]
        self.assertEqual(packets, "0", "Some packet hit the INPUT rule")

    def test_100_late_xldevd_startup(self):
        """Regression test for #1990

        :type self: qubes.tests.SystemTestCase | VmNetworkingMixin
        """
        # Simulater late xl devd startup
        cmd = "systemctl stop xendriverdomain"
        if "guix" in self.template:
            cmd = "herd stop xendriverdomain"
        if self.run_cmd(self.testnetvm, cmd) != 0:
            self.fail("Command failed on '%s': '%s'" % (self.testnetvm, cmd))
        self.loop.run_until_complete(self.start_vm(self.testvm1))

        cmd = "systemctl start xendriverdomain"
        if "guix" in self.template:
            cmd = "herd start xendriverdomain"
        if self.run_cmd(self.testnetvm, cmd) != 0:
            self.fail("Command failed on '%s': '%s'" % (self.testnetvm, cmd))

        # let it initialize the interface(s)
        time.sleep(1)

        self.assertEqual(self.run_cmd(self.testvm1, self.ping_ip), 0)

    def test_110_dynamic_attach(self):
        self.testvm1.netvm = None
        self.loop.run_until_complete(self.start_vm(self.testvm1))
        self.testvm1.netvm = self.testnetvm
        # wait for it to settle down
        ping_cmd = f"until ping -W 1 -n -c 1 {self.test_ip}; do sleep 1; done"
        self.assertEqual(self.run_cmd(self.testvm1, ping_cmd, timeout=10), 0)

    def test_111_dynamic_detach_attach(self):
        self.loop.run_until_complete(self.start_vm(self.testvm1))
        self.testvm1.netvm = None
        # wait for it to settle down
        self.loop.run_until_complete(
            self.testvm1.run_for_stdio("udevadm settle")
        )
        self.testvm1.netvm = self.testnetvm
        ping_cmd = f"until ping -W 1 -n -c 1 {self.test_ip}; do sleep 1; done"
        self.assertEqual(self.run_cmd(self.testvm1, ping_cmd, timeout=10), 0)

    def test_112_reattach_after_provider_shutdown(self):
        self.proxy = self.app.add_new_vm(
            qubes.vm.appvm.AppVM, name=self.make_vm_name("proxy"), label="red"
        )
        self.proxy.provides_network = True
        self.proxy.netvm = self.testnetvm
        self.loop.run_until_complete(self.proxy.create_on_disk())
        self.testvm1.netvm = self.proxy

        self.loop.run_until_complete(self.start_vm(self.testvm1))
        self.loop.run_until_complete(self.proxy.shutdown(force=True, wait=True))
        self.loop.run_until_complete(self.start_vm(self.proxy))
        # wait for it to settle down
        self.loop.run_until_complete(self.wait_for_session(self.proxy))
        self.assertEqual(self.run_cmd(self.testvm1, self.ping_ip), 0)

    def test_113_reattach_after_provider_kill(self):
        self.proxy = self.app.add_new_vm(
            qubes.vm.appvm.AppVM, name=self.make_vm_name("proxy"), label="red"
        )
        self.proxy.provides_network = True
        self.proxy.netvm = self.testnetvm
        self.loop.run_until_complete(self.proxy.create_on_disk())
        self.testvm1.netvm = self.proxy

        self.loop.run_until_complete(self.start_vm(self.testvm1))
        self.loop.run_until_complete(self.proxy.kill())
        self.loop.run_until_complete(self.start_vm(self.proxy))
        self.assertEqual(self.run_cmd(self.testvm1, self.ping_ip), 0)

    def test_114_reattach_after_provider_crash(self):
        self.proxy = self.app.add_new_vm(
            qubes.vm.appvm.AppVM, name=self.make_vm_name("proxy"), label="red"
        )
        self.proxy.provides_network = True
        self.proxy.netvm = self.testnetvm
        self.loop.run_until_complete(self.proxy.create_on_disk())
        self.testvm1.netvm = self.proxy

        self.loop.run_until_complete(self.start_vm(self.testvm1))
        p = self.loop.run_until_complete(
            self.proxy.run("echo c > /proc/sysrq-trigger", user="root")
        )
        self.loop.run_until_complete(p.wait())
        timeout = 10
        while self.proxy.is_running():
            self.loop.run_until_complete(asyncio.sleep(1))
            timeout -= 1
            self.assertGreater(timeout, 0, "timeout waiting for crash cleanup")
        self.loop.run_until_complete(self.start_vm(self.proxy))
        self.assertEqual(self.run_cmd(self.testvm1, self.ping_ip), 0)

    def _stubdom_vifs(self):
        return self.app.vmm.xs.ls(
            "", "/local/domain/{}/device/vif".format(self.testvm1.stubdom_xid)
        )

    def _dynamic_netvm_change(self):
        self.assertEqual(self.run_cmd(self.testvm1, self.ping_ip), 0)
        self.testvm1.netvm = self.testnetvm2
        # only the new netvm can answer now
        cmd = "ip addr del {}/24 dev test0".format(self.test_ip)
        self.assertEqual(self.run_cmd(self.testnetvm, cmd), 0)
        self.assertEqual(self.run_cmd(self.testvm1, self.ping_deadline_ip), 0)

    def test_115_dynamic_netvm_change_hvm(self):
        """Change netvm of a running HVM

        Linux unplugs the emulated network card at boot and uses the Xen PV
        network driver, so the traffic goes through the HVM's own vif.
        """
        self.testvm1.virt_mode = "hvm"
        self.loop.run_until_complete(self.start_vm(self.testvm1))
        self.assertFalse(self._stubdom_vifs())
        self._dynamic_netvm_change()

    def test_116_dynamic_netvm_change_hvm_emulated_nic(self):
        """Change netvm of a running HVM that uses the emulated network card

        With xen_emul_unplug=ide-disks Linux keeps the card, and without
        xen_netfront it has to use it, so the traffic goes through the
        stubdomain's vif.
        """
        self.testvm1.virt_mode = "hvm"
        self.testvm1.kernelopts += (
            " xen_emul_unplug=ide-disks module_blacklist=xen_netfront"
        )
        self.loop.run_until_complete(self.start_vm(self.testvm1))
        self.assertTrue(self._stubdom_vifs())
        self._dynamic_netvm_change()

    def test_200_fake_ip_simple(self):
        """Test hiding VM real IP

        :type self: qubes.tests.SystemTestCase | VmNetworkingMixin
        """
        self.testvm1.features["net.fake-ip"] = "192.168.1.128"
        self.testvm1.features["net.fake-gateway"] = "192.168.1.1"
        self.testvm1.features["net.fake-netmask"] = "255.255.255.0"
        self.app.save()
        self.loop.run_until_complete(self.start_vm(self.testvm1))
        self.assertEqual(self.run_cmd(self.testvm1, self.ping_ip), 0)
        self.assertEqual(self.run_cmd(self.testvm1, self.ping_name), 0)

        try:
            output, _ = self.loop.run_until_complete(
                self.testvm1.run_for_stdio("ip addr show dev eth0", user="root")
            )
        except subprocess.CalledProcessError:
            self.fail("ip addr show dev eth0 failed")

        output = output.decode()
        self.assertIn("192.168.1.128", output)
        self.assertNotIn(str(self.testvm1.ip), output)

        try:
            output, _ = self.loop.run_until_complete(
                self.testvm1.run_for_stdio("ip route show", user="root")
            )
        except subprocess.CalledProcessError:
            self.fail("ip route show failed")

        output = output.decode()
        self.assertIn("192.168.1.1", output)
        self.assertNotIn(str(self.testvm1.netvm.ip), output)

    def test_201_fake_ip_without_gw(self):
        """Test hiding VM real IP

        :type self: qubes.tests.SystemTestCase | VmNetworkingMixin
        """
        self.testvm1.features["net.fake-ip"] = "192.168.1.128"
        self.app.save()
        self.loop.run_until_complete(self.start_vm(self.testvm1))
        self.assertEqual(self.run_cmd(self.testvm1, self.ping_ip), 0)
        self.assertEqual(self.run_cmd(self.testvm1, self.ping_name), 0)

        try:
            output, _ = self.loop.run_until_complete(
                self.testvm1.run_for_stdio("ip addr show dev eth0", user="root")
            )
        except subprocess.CalledProcessError:
            self.fail("ip addr show dev eth0 failed")

        output = output.decode()
        self.assertIn("192.168.1.128", output)
        self.assertNotIn(str(self.testvm1.ip), output)

    def test_202_fake_ip_firewall(self):
        """Test hiding VM real IP, firewall

        :type self: qubes.tests.SystemTestCase | VmNetworkingMixin
        """
        self.testvm1.features["net.fake-ip"] = "192.168.1.128"
        self.testvm1.features["net.fake-gateway"] = "192.168.1.1"
        self.testvm1.features["net.fake-netmask"] = "255.255.255.0"

        self.proxy = self.app.add_new_vm(
            qubes.vm.appvm.AppVM, name=self.make_vm_name("proxy"), label="red"
        )
        self.proxy.provides_network = True
        self.loop.run_until_complete(self.proxy.create_on_disk())
        self.proxy.netvm = self.testnetvm
        self.testvm1.netvm = self.proxy
        self.app.save()

        # block all but ICMP and DNS

        self.testvm1.firewall.rules = [
            qubes.firewall.Rule(None, action="accept", proto="icmp"),
            qubes.firewall.Rule(None, action="accept", specialtarget="dns"),
        ]
        self.testvm1.firewall.save()
        self.loop.run_until_complete(self.start_vm(self.testvm1))
        self.assertTrue(self.proxy.is_running())

        server = self.loop.run_until_complete(
            self.testnetvm.run("socat TCP-LISTEN:1234,fork EXEC:/bin/uname")
        )

        try:
            self.assertEqual(
                self.run_cmd(self.proxy, self.ping_ip),
                0,
                "Ping by IP from ProxyVM failed",
            )
            self.assertEqual(
                self.run_cmd(self.proxy, self.ping_name),
                0,
                "Ping by name from ProxyVM failed",
            )
            self.assertEqual(
                self.run_cmd(self.testvm1, self.ping_ip),
                0,
                "Ping by IP should be allowed",
            )
            self.assertEqual(
                self.run_cmd(self.testvm1, self.ping_name),
                0,
                "Ping by name should be allowed",
            )
            client_cmd = "socat TCP:{}:1234 -".format(self.test_ip)
            self.assertNotEqual(
                self.run_cmd(self.testvm1, client_cmd),
                0,
                "TCP connection should be blocked",
            )
        finally:
            server.terminate()
            self.loop.run_until_complete(server.wait())

    def test_203_fake_ip_inter_vm_allow(self):
        """Access VM with "fake IP" from other VM (when firewall allows)

        :type self: qubes.tests.SystemTestCase | VmNetworkingMixin
        """
        self.proxy = self.app.add_new_vm(
            qubes.vm.appvm.AppVM, name=self.make_vm_name("proxy"), label="red"
        )
        self.loop.run_until_complete(self.proxy.create_on_disk())
        self.proxy.provides_network = True
        self.proxy.netvm = self.testnetvm
        self.testvm1.netvm = self.proxy
        self.testvm1.features["net.fake-ip"] = "192.168.1.128"
        self.testvm1.features["net.fake-gateway"] = "192.168.1.1"
        self.testvm1.features["net.fake-netmask"] = "255.255.255.0"

        self.testvm2 = self.app.add_new_vm(
            qubes.vm.appvm.AppVM, name=self.make_vm_name("vm2"), label="red"
        )
        self.loop.run_until_complete(self.testvm2.create_on_disk())
        self.testvm2.netvm = self.proxy
        self.app.save()

        self.loop.run_until_complete(self.start_vm(self.testvm1))
        self.loop.run_until_complete(self.start_vm(self.testvm2))

        cmd = "nft add ip qubes custom-forward ip saddr "
        cmd += "{} ip daddr {} accept".format(self.testvm2.ip, self.testvm1.ip)
        try:
            self.loop.run_until_complete(
                self.proxy.run_for_stdio(cmd, user="root")
            )
        except subprocess.CalledProcessError as e:
            raise AssertionError(
                "{} failed with: {}".format(cmd, e.returncode)
            ) from None

        try:
            cmd = "nft add ip qubes custom-input ip saddr "
            cmd += "{} counter accept".format(self.testvm2.ip)
            self.loop.run_until_complete(
                self.testvm1.run_for_stdio(cmd, user="root")
            )
        except subprocess.CalledProcessError as e:
            raise AssertionError(
                "{} failed with: {}".format(cmd, e.returncode)
            ) from None

        self.assertEqual(
            self.run_cmd(
                self.testvm2, self.ping_cmd.format(target=self.testvm1.ip)
            ),
            0,
        )

        try:
            cmd = "nft list chain ip qubes custom-input | grep {}".format(
                self.testvm2.ip
            )
            stdout, _ = self.loop.run_until_complete(
                self.testvm1.run_for_stdio(cmd, user="root")
            )
        except subprocess.CalledProcessError as e:
            raise AssertionError(
                "{} failed with {}".format(cmd, e.returncode)
            ) from None
        self.assertNotEqual(
            stdout.decode().split()[-2], "0", "Packets didn't managed to the VM"
        )

    def test_204_fake_ip_proxy(self):
        """Test hiding VM real IP

        :type self: qubes.tests.SystemTestCase | VmNetworkingMixin
        """
        self.proxy = self.app.add_new_vm(
            qubes.vm.appvm.AppVM, name=self.make_vm_name("proxy"), label="red"
        )
        self.loop.run_until_complete(self.proxy.create_on_disk())
        self.proxy.provides_network = True
        self.proxy.netvm = self.testnetvm
        self.proxy.features["net.fake-ip"] = "192.168.1.128"
        self.proxy.features["net.fake-gateway"] = "192.168.1.1"
        self.proxy.features["net.fake-netmask"] = "255.255.255.0"
        self.testvm1.netvm = self.proxy
        self.app.save()
        self.loop.run_until_complete(self.start_vm(self.testvm1))

        self.assertEqual(self.run_cmd(self.proxy, self.ping_ip), 0)
        self.assertEqual(self.run_cmd(self.proxy, self.ping_name), 0)

        self.assertEqual(self.run_cmd(self.testvm1, self.ping_ip), 0)
        self.assertEqual(self.run_cmd(self.testvm1, self.ping_name), 0)

        try:
            output, _ = self.loop.run_until_complete(
                self.proxy.run_for_stdio("ip addr show dev eth0", user="root")
            )
        except subprocess.CalledProcessError:
            self.fail("ip addr show dev eth0 failed")
        output = output.decode()
        self.assertIn("192.168.1.128", output)
        self.assertNotIn(str(self.testvm1.ip), output)

        try:
            output, _ = self.loop.run_until_complete(
                self.proxy.run_for_stdio("ip route show", user="root")
            )
        except subprocess.CalledProcessError:
            self.fail("ip route show failed")
        output = output.decode()
        self.assertIn("192.168.1.1", output)
        self.assertNotIn(str(self.testvm1.netvm.ip), output)

        try:
            output, _ = self.loop.run_until_complete(
                self.testvm1.run_for_stdio("ip addr show dev eth0", user="root")
            )
        except subprocess.CalledProcessError:
            self.fail("ip addr show dev eth0 failed")
        output = output.decode()
        self.assertNotIn("192.168.1.128", output)
        self.assertIn(str(self.testvm1.ip), output)

        try:
            output, _ = self.loop.run_until_complete(
                self.testvm1.run_for_stdio("ip route show", user="root")
            )
        except subprocess.CalledProcessError:
            self.fail("ip route show failed")
        output = output.decode()
        self.assertIn("192.168.1.128", output)
        self.assertNotIn(str(self.proxy.ip), output)

    def test_210_custom_ip_simple(self):
        """Custom AppVM IP

        :type self: qubes.tests.SystemTestCase | VmNetworkingMixin
        """
        self.testvm1.ip = "192.168.1.1"
        self.app.save()
        self.loop.run_until_complete(self.start_vm(self.testvm1))
        self.assertEqual(self.run_cmd(self.testvm1, self.ping_ip), 0)
        self.assertEqual(self.run_cmd(self.testvm1, self.ping_name), 0)

    def test_211_custom_ip_proxy(self):
        """Custom ProxyVM IP

        :type self: qubes.tests.SystemTestCase | VmNetworkingMixin
        """
        self.proxy = self.app.add_new_vm(
            qubes.vm.appvm.AppVM, name=self.make_vm_name("proxy"), label="red"
        )
        self.loop.run_until_complete(self.proxy.create_on_disk())
        self.proxy.provides_network = True
        self.proxy.netvm = self.testnetvm
        self.proxy.ip = "192.168.1.1"
        self.testvm1.netvm = self.proxy
        self.app.save()

        self.loop.run_until_complete(self.start_vm(self.testvm1))

        self.assertEqual(self.run_cmd(self.testvm1, self.ping_ip), 0)
        self.assertEqual(self.run_cmd(self.testvm1, self.ping_name), 0)

    def test_212_custom_ip_firewall(self):
        """Custom VM IP and firewall

        :type self: qubes.tests.SystemTestCase | VmNetworkingMixin
        """
        self.testvm1.ip = "192.168.1.1"

        self.proxy = self.app.add_new_vm(
            qubes.vm.appvm.AppVM, name=self.make_vm_name("proxy"), label="red"
        )
        self.proxy.provides_network = True
        self.loop.run_until_complete(self.proxy.create_on_disk())
        self.proxy.netvm = self.testnetvm
        self.testvm1.netvm = self.proxy
        self.app.save()

        # block all but ICMP and DNS

        self.testvm1.firewall.rules = [
            qubes.firewall.Rule(None, action="accept", proto="icmp"),
            qubes.firewall.Rule(None, action="accept", specialtarget="dns"),
        ]
        self.testvm1.firewall.save()
        self.loop.run_until_complete(self.start_vm(self.testvm1))
        self.assertTrue(self.proxy.is_running())

        server = self.loop.run_until_complete(
            self.testnetvm.run("socat TCP-LISTEN:1234,fork EXEC:/bin/uname")
        )

        try:
            self.assertEqual(
                self.run_cmd(self.proxy, self.ping_ip),
                0,
                "Ping by IP from ProxyVM failed",
            )
            self.assertEqual(
                self.run_cmd(self.proxy, self.ping_name),
                0,
                "Ping by name from ProxyVM failed",
            )
            self.assertEqual(
                self.run_cmd(self.testvm1, self.ping_ip),
                0,
                "Ping by IP should be allowed",
            )
            self.assertEqual(
                self.run_cmd(self.testvm1, self.ping_name),
                0,
                "Ping by name should be allowed",
            )
            client_cmd = "socat TCP:{}:1234 -".format(self.test_ip)
            self.assertNotEqual(
                self.run_cmd(self.testvm1, client_cmd),
                0,
                "TCP connection should be blocked",
            )
        finally:
            server.terminate()
            self.loop.run_until_complete(server.wait())


def create_testcases_for_templates():
    yield from qubes.tests.create_testcases_for_templates(
        "VmNetworking",
        VmNetworkingMixin,
        qubes.tests.SystemTestCase,
        module=sys.modules[__name__],
    )


def load_tests(loader, tests, _pattern):
    tests.addTests(loader.loadTestsFromNames(create_testcases_for_templates()))
    return tests


qubes.tests.maybe_create_testcases_on_import(create_testcases_for_templates)
