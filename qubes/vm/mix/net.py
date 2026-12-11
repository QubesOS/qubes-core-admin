#
# The Qubes OS Project, https://www.qubes-os.org/
#
# Copyright (C) 2010-2016  Joanna Rutkowska <joanna@invisiblethingslab.com>
# Copyright (C) 2013-2016  Marek Marczykowski-Górecki
#                              <marmarek@invisiblethingslab.com>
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

"""This module contains the NetVMMixin"""

import asyncio
import ipaddress
import re

import libvirt  # pylint: disable=import-error
import lxml.etree
import qubes
import qubes.config
import qubes.events
import qubes.firewall
import qubes.exc


def _setter_mac(self, prop, value):
    """Helper for setting the MAC address"""
    # pylint: disable=unused-argument
    if not isinstance(value, str):
        raise ValueError("MAC address must be a string")
    value = value.lower()
    if re.match(r"\A([0-9a-f][0-9a-f]:){5}[0-9a-f][0-9a-f]\Z", value) is None:
        raise ValueError("Invalid MAC address value")
    return value


def _default_ip(self):
    if not self.is_networked():
        return None
    if self.netvm is not None:
        return self.netvm.get_ip_for_vm(self)  # pylint: disable=no-member

    return self.get_ip_for_vm(self)


def _default_ip6(self):
    if not self.is_networked():
        return None
    if not self.features.check_with_netvm("ipv6", False):
        return None
    if self.netvm is not None:
        return self.netvm.get_ip6_for_vm(self)  # pylint: disable=no-member

    return self.get_ip6_for_vm(self)


def _setter_netvm(self, prop, value):
    # pylint: disable=unused-argument
    if value is None:
        return None
    if not value.provides_network:
        raise qubes.exc.QubesValueError(
            "The {!s} qube does not provide network".format(value)
        )

    # skip check for netvm loops during qubes.xml loading, to avoid tricky
    # loading order
    if self.events_enabled:
        if value is self or value in self.app.domains.get_vms_connected_to(
            self
        ):
            raise qubes.exc.QubesValueError("Loops in network are unsupported")
        if is_vm_active(self):
            check_ip_conflict(value, self, *addresses_on(self, value))
    return value


def is_vm_active(vm):
    """Check whether *vm* holds its addresses on its NetVM: it is starting,
    running, paused or shutting down.

    The cached power state is checked first, so a qube in the middle of
    its startup counts, and its state is not reset.
    """
    state = getattr(vm, "_power_state", None)
    if state not in (None, "NA"):
        return state != "Halted"
    return vm.is_running()


def addresses_on(vm, netvm):
    """The IPv4 and IPv6 address *vm* has, or would have, on *netvm*"""
    if vm.netvm is netvm:
        return vm.ip, vm.ip6
    ip = netvm.get_ip_for_vm(vm) if vm.property_is_default("ip") else vm.ip
    if not vm.property_is_default("ip6"):
        ip6 = vm.ip6
    else:
        if "ipv6" in vm.features:
            ipv6_enabled = bool(vm.features["ipv6"])
        else:
            ipv6_enabled = bool(netvm.features.check_with_netvm("ipv6", False))
        ip6 = netvm.get_ip6_for_vm(vm) if ipv6_enabled else None
    return ip, ip6


def held_addresses_on(vm, netvm):
    """All IPv4 and IPv6 addresses *vm* holds on *netvm*, including any
    live interface address before detach or shutdown"""
    addrs = []
    active = getattr(vm, "_active_net", None)
    if active is not None and active[0] == netvm.qid:
        for addr in active[1:]:
            if addr is not None and addr not in addrs:
                addrs.append(addr)
    if getattr(vm, "netvm", None) is netvm:
        for addr in (vm.ip, vm.ip6):
            if addr is not None and addr not in addrs:
                addrs.append(addr)
    return tuple(addrs)


def effective_addresses_on(vm, netvm):
    """The live IPv4 and IPv6 address *vm* currently uses on *netvm*"""
    active = getattr(vm, "_active_net", None)
    if is_vm_active(vm) and active is not None and active[0] == netvm.qid:
        return active[1], active[2]
    return vm.ip, vm.ip6


def find_active_ip_owner(netvm, vm, addr):
    """Return another qube holding *addr* on *netvm* while not halted"""
    if netvm is None or addr is None:
        return None
    for other in netvm.app.domains:
        if other is vm or addr not in held_addresses_on(other, netvm):
            continue
        if is_vm_active(other):
            return other
    return None


def check_ip_conflict(netvm, vm, *addrs):
    """Refuse to use *addrs* for *vm* on *netvm* if a qube that is not
    halted already uses one of them there

    Halted qubes may share an address, for example a qube and its clone.
    Only one of them can run at a time, see :py:meth:`NetVMMixin.on_pre_spawn`.
    """
    for addr in addrs:
        owner = find_active_ip_owner(netvm, vm, addr)
        if owner is not None:
            vm.log.warning(
                "Address %s is already used by running qube %s on %s",
                addr,
                owner.name,
                netvm.name,
            )
            raise qubes.exc.QubesValueError(
                "Address {!s} is already used by another running qube on "
                "{!s}".format(addr, netvm)
            )


def check_default_netvm_ip_conflict(netvm, moving):
    """Refuse to connect the qubes in *moving*, which are not halted, to
    *netvm* if two qubes that are not halted would use the same address
    there"""
    moving_set = set(moving)
    used = {}
    for other in netvm.app.domains:
        if other not in moving_set and is_vm_active(other):
            for addr in held_addresses_on(other, netvm):
                used.setdefault(addr, other)
    for vm in moving:
        for addr in (*held_addresses_on(vm, netvm), *addresses_on(vm, netvm)):
            if addr is None:
                continue
            owner = used.setdefault(addr, vm)
            if owner is not vm:
                vm.log.warning(
                    "Address %s of %s is already used by running qube %s "
                    "on %s",
                    addr,
                    vm.name,
                    owner.name,
                    netvm.name,
                )
                raise qubes.exc.QubesValueError(
                    "Address {!s} is already used by another running "
                    "qube on {!s}".format(addr, netvm)
                )


def static_addresses(domains):
    """The ``ip`` and ``ip6`` addresses explicitly set or actively held on
    *domains*"""
    addrs = set()
    for vm in domains:
        for name in ("ip", "ip6"):
            if hasattr(vm, name) and not vm.property_is_default(name):
                addrs.add(getattr(vm, name))
        active = getattr(vm, "_active_net", None)
        if active is not None and is_vm_active(vm):
            addrs.update(active[1:])
    addrs.discard(None)
    return addrs


def automatic_addresses(vmid, disposable=False):
    """The IPv4 and IPv6 address a qube with this qid (or dispid, for
    a disposable) gets by default, see :py:meth:`NetVMMixin.get_ip_for_vm`
    """
    if disposable:
        prefix, prefix6 = "10.138", "a8a"
    else:
        prefix, prefix6 = "10.137", "a89"
    addrs = {
        ipaddress.IPv6Address(
            "{}::{}:{:x}".format(qubes.config.qubes_ipv6_prefix, prefix6, vmid)
        )
    }
    try:
        addrs.add(vmid_to_ipv4(prefix, vmid))
    except ValueError:
        pass
    return addrs


def _setter_ip(self, prop, value):
    # pylint: disable=unused-argument
    value = ipaddress.IPv4Address(value)
    if self.events_enabled and self.netvm is not None and is_vm_active(self):
        check_ip_conflict(self.netvm, self, value)
    return value


def _setter_ip6(self, prop, value):
    # pylint: disable=unused-argument
    value = ipaddress.IPv6Address(value)
    if self.events_enabled and self.netvm is not None and is_vm_active(self):
        check_ip_conflict(self.netvm, self, value)
    return value


def _setter_provides_network(self, prop, value):
    value = qubes.property.bool(self, prop, value)
    if not value:
        if list(self.connected_vms):
            raise qubes.exc.QubesValueError(
                "The qube is still used by other qubes, change theirs "
                "'netvm' first"
            )

    return value


class StrSerializableTuple(tuple):
    def __str__(self):
        # verify it can be deserialized later(currently 'dns'
        # property is the only using this, and it is safe)
        if any(" " in el for el in self):
            raise ValueError("space found in a list element {!r}".format(self))
        return " ".join(self)


def vmid_to_ipv4(prefix, vmid):
    if vmid not in range(1, 256 * 254 + 1):
        raise ValueError("vmid out of range")
    # avoid .0 and .255 addresses, it may trip some heuristics
    # if OS assumes /24 netmask
    # don't reserve first .1 for vmid 0, as it is invalid
    vmid -= 1
    return ipaddress.IPv4Address(
        "{}.{}.{}".format(prefix, vmid // 254, (vmid % 254) + 1)
    )


class NetVMMixin(qubes.events.Emitter):
    """Mixin containing network functionality"""

    mac = qubes.property(
        "mac",
        type=str,
        default="00:16:3e:5e:6c:00",
        setter=_setter_mac,
        doc="MAC address of the NIC emulated inside VM",
    )

    ip = qubes.property(
        "ip",
        type=ipaddress.IPv4Address,
        default=_default_ip,
        setter=_setter_ip,
        clone=False,
        doc="IP address of this domain.",
    )

    ip6 = qubes.property(
        "ip6",
        type=ipaddress.IPv6Address,
        default=_default_ip6,
        setter=_setter_ip6,
        clone=False,
        doc="IPv6 address of this domain.",
    )

    # CORE2: swallowed uses_default_netvm
    netvm = qubes.VMProperty(
        "netvm",
        load_stage=4,
        allow_none=True,
        default=(lambda self: self.app.default_netvm),
        setter=_setter_netvm,
        doc="""VM that provides network connection to this domain. When
            `None`, machine is disconnected. When absent, domain uses default
            NetVM.""",
    )

    provides_network = qubes.property(
        "provides_network",
        default=False,
        type=bool,
        setter=_setter_provides_network,
        doc="""If this domain can act as network provider (formerly known as
            NetVM or ProxyVM)""",
    )

    @property
    def firewall_conf(self):
        return "firewall.xml"

    #
    # used in networked appvms or proxyvms (netvm is not None)
    #

    @qubes.stateless_property
    def visible_ip(self):
        """IP address of this domain as seen by the domain."""
        return self.features.check_with_template("net.fake-ip", None) or self.ip

    @qubes.stateless_property
    def visible_ip6(self):
        """IPv6 address of this domain as seen by the domain."""
        return self.ip6

    @qubes.stateless_property
    def visible_gateway(self):
        """Default gateway of this domain as seen by the domain."""
        return self.features.check_with_template("net.fake-gateway", None) or (
            self.netvm.gateway if self.netvm else None
        )

    @qubes.stateless_property
    def visible_gateway6(self):
        """Default (IPv6) gateway of this domain as seen by the domain."""
        if self.features.check_with_netvm("ipv6", False):
            return self.netvm.gateway6 if self.netvm else None
        return None

    @qubes.stateless_property
    def visible_netmask(self):
        """Netmask as seen by the domain."""
        return self.features.check_with_template("net.fake-netmask", None) or (
            self.netvm.netmask if self.netvm else None
        )

    #
    # used in netvms (provides_network=True)
    # those properties and methods are most likely accessed as vm.netvm.<prop>
    #

    @staticmethod
    def get_ip_for_vm(vm):
        """
        Get IP address for (appvm) domain connected to this (netvm) domain.
        """
        import qubes.vm.dispvm  # pylint: disable=redefined-outer-name

        if isinstance(vm, qubes.vm.dispvm.DispVM):
            return vmid_to_ipv4("10.138", vm.dispid)

        return vmid_to_ipv4("10.137", vm.qid)

    @staticmethod
    def get_ip6_for_vm(vm):
        """Get IPv6 address for (appvm) domain connected to this (netvm) domain.

        Default address is constructed with Qubes-specific site-local prefix,
        and IPv4 suffix (0xa89 is 10.137.).
        """
        import qubes.vm.dispvm  # pylint: disable=redefined-outer-name

        if isinstance(vm, qubes.vm.dispvm.DispVM):
            return ipaddress.IPv6Address(
                "{}::a8a:{:x}".format(qubes.config.qubes_ipv6_prefix, vm.dispid)
            )

        return ipaddress.IPv6Address(
            "{}::a89:{:x}".format(qubes.config.qubes_ipv6_prefix, vm.qid)
        )

    @qubes.stateless_property
    def gateway(self):
        """Gateway for other domains that use this domain as netvm."""
        return self.visible_ip if self.provides_network else None

    @qubes.stateless_property
    def gateway6(self):
        """Gateway (IPv6) for other domains that use this domain as netvm."""
        if self.features.check_with_netvm("ipv6", False):
            return self.visible_ip6 if self.provides_network else None
        return None

    @property
    def netmask(self):
        """Netmask for gateway address."""
        return "255.255.255.255" if self.is_networked() else None

    @property
    def connected_vms(self):
        """Return a generator containing all domains connected to the current
        NetVM.
        """
        for vm in self.app.domains:
            if getattr(vm, "netvm", None) is self:
                yield vm

    #
    # used in both
    #

    @qubes.stateless_property
    def dns(self):
        """DNS servers set up for this domain."""
        if self.netvm is not None or self.provides_network:
            return StrSerializableTuple(
                (
                    "10.139.1.1",
                    "10.139.1.2",
                )
            )

        return None

    def __init__(self, *args, **kwargs):
        self._firewall = None
        self._active_net = None
        super().__init__(*args, **kwargs)

    def _recover_active_net(self):
        """Recover live interface NetVM and IPs from libvirt on domain-load"""
        if self.app.vmm.offline_mode or not self.is_running():
            return
        libvirt_domain = self.libvirt_domain
        if libvirt_domain is None:
            return
        try:
            xml = libvirt_domain.XMLDesc()
            root = (
                lxml.etree.fromstring(xml)
                if isinstance(xml, (str, bytes)) and xml
                else None
            )
        except (libvirt.libvirtError, lxml.etree.XMLSyntaxError):
            root = None
        eth = (
            root.find(".//interface[@type='ethernet']")
            if root is not None
            else None
        )
        backend = eth.find("backenddomain") if eth is not None else None
        backend_name = backend.get("name") if backend is not None else None
        if not backend_name or backend_name not in self.app.domains:
            return
        active_ip = None
        active_ip6 = None
        for ip_elem in eth.findall("ip"):
            addr = ip_elem.get("address")
            if not addr:
                continue
            try:
                if ip_elem.get("family") == "ipv6":
                    if active_ip6 is None:
                        active_ip6 = ipaddress.IPv6Address(addr)
                elif active_ip is None:
                    active_ip = ipaddress.IPv4Address(addr)
            except ValueError:
                continue
        self._active_net = (
            self.app.domains[backend_name].qid,
            active_ip,
            active_ip6,
        )

    def _active_netvm(self, qid):
        try:
            return self.app.domains[qid]
        except KeyError:
            return None

    def _restore_shared_ip_owners(self, netvm, *addrs):
        """Restore firewall and mapped-IP entries for any active qube that
        shared *addrs* with *self* on *netvm*"""
        if isinstance(netvm, int):
            netvm = self._active_netvm(netvm)
        if netvm is None or not netvm.is_running():
            return
        restored = set()
        for addr in addrs:
            owner = find_active_ip_owner(netvm, self, addr)
            if owner is not None and owner not in restored:
                restored.add(owner)
                netvm.set_mapped_ip_info_for_vm(owner)
                netvm.reload_firewall_for_vm(owner)

    @qubes.events.handler("domain-load")
    def on_domain_load_netvm_loop_check(self, event):
        # pylint: disable=unused-argument
        self._recover_active_net()
        # make sure there are no netvm loops - which could cause qubesd
        # looping infinitely
        if not self.netvm:
            return
        if self is self.netvm:
            self.log.error(
                "vm '%s' network-connected to itself, breaking the "
                "connection",
                self.name,
            )
            self.netvm = None
        elif self.netvm in self.app.domains.get_vms_connected_to(self):
            self.log.error(
                "netvm loop detected on '%s', breaking the connection",
                self.name,
            )
            self.netvm = None

    @qubes.events.handler("domain-start-failed")
    def on_domain_start_failed_net(self, event, **kwargs):
        """Clear active network state if startup fails after pre-spawn"""
        # pylint: disable=unused-argument
        old_active = self._active_net
        self._active_net = None
        if old_active is not None:
            self._restore_shared_ip_owners(old_active[0], *old_active[1:])

    @qubes.events.handler("domain-shutdown")
    def on_domain_shutdown_net(self, event, **kwargs):
        """Cleanup network interfaces of connected, running VMs.

        This will allow re-reconnecting them cleanly later.
        """
        # pylint: disable=unused-argument
        deferred_from = self.features.get("deferred-netvm-original", None)
        if deferred_from is not None:
            del self.features["deferred-netvm-original"]
        old_active = self._active_net
        self._active_net = None
        # a running qube that shared an address with this one had its
        # traffic blocked, see reload_firewall_for_vm()
        if old_active is not None:
            self._restore_shared_ip_owners(old_active[0], *old_active[1:])
        if self.netvm is not None:
            self._restore_shared_ip_owners(self.netvm, self.ip, self.ip6)
        for vm in self.connected_vms:
            if not vm.is_running():
                continue
            try:
                vm.detach_network()
            except (qubes.exc.QubesException, libvirt.libvirtError):
                # ignore errors
                pass
        for vm in self.app.domains:
            active = getattr(vm, "_active_net", None)
            if active is not None and active[0] == self.qid:
                vm._active_net = None  # pylint: disable=protected-access

    @qubes.events.handler("domain-start")
    async def on_domain_started_net(self, event, **kwargs):
        """Connect this domain to its downstream domains. Also reload firewall
        in its netvm.

        This is needed when starting netvm *after* its connected domains.
        """  # pylint: disable=unused-argument

        if self.netvm:
            self.netvm.reload_firewall_for_vm(self)  # pylint: disable=no-member

        if not self.provides_network:
            return

        for vm in self.connected_vms:
            if not vm.is_running() or vm.is_paused():
                continue
            vm.log.info("Attaching network")
            try:
                deferred_from = vm.features.get("deferred-netvm-original", None)
                if deferred_from is not None:
                    await vm.apply_deferred_netvm()
                else:
                    vm.attach_network()
            except (qubes.exc.QubesException, libvirt.libvirtError):
                vm.log.warning("Cannot attach network", exc_info=1)

    async def apply_deferred_netvm(self):
        """Apply deferred netvm changes in case qube could not apply it at the
        time it was requested."""
        if getattr(self, "is_preload", False):
            # Networking of preloaded disposable must be done when it is being
            # marked as used, so we guarantee that it finishes before the user
            # can use the disposable.
            return
        deferred_from = self.features.get("deferred-netvm-original", None)
        if deferred_from is None:
            return
        oldvalue = None
        if deferred_from in self.app.domains:
            oldvalue = self.app.domains[deferred_from]
        if self.netvm and not self.netvm.is_running():
            # Too early to create routing table. Happens when shutting down
            # netvm and not starting it before attempting to use the client.
            # This function will be called again by domain-start of the netvm.
            return
        self.fire_event(
            "property-pre-set:netvm",
            pre_event=True,
            name="netvm",
            newvalue=self.netvm,
            oldvalue=oldvalue,
        )
        if self.netvm:
            self.fire_event(
                "property-set:netvm",
                name="netvm",
                newvalue=self.netvm,
                oldvalue=oldvalue,
            )
        del self.features["deferred-netvm-original"]
        # Guarantee that uplink has been concluded (established or absent).
        await asyncio.wait_for(
            self.run_service_for_stdio(
                "qubes.WaitForNetworkUplink", user="root"
            ),
            timeout=10,
        )

    @qubes.events.handler("domain-unpaused")
    async def on_domain_unpaused_net(
        self, event, **kwargs
    ):  # pylint: disable=unused-argument
        """Check for deferred netvm changes in case qube was paused while
        changes happened."""
        if not self.is_fully_usable():
            return
        await self.apply_deferred_netvm()

    @qubes.events.handler("domain-pre-shutdown")
    def on_domain_pre_shutdown(self, event, force=False):
        """Checks before NetVM shutdown if any connected domains are running.
        If `force` is `True` tries to detach network interfaces of connected
        vms
        """  # pylint: disable=unused-argument
        if not self.provides_network:
            return

        connected_vms = [
            vm
            for vm in self.connected_vms
            if vm.is_running() and not getattr(vm, "is_preload", False)
        ]
        if connected_vms and not force:
            raise qubes.exc.QubesVMInUseError(
                self,
                "There are other VMs connected to this VM: {}".format(
                    ", ".join(vm.name for vm in connected_vms)
                ),
            )

    def attach_network(self):
        """Attach network in this machine to it's netvm."""

        if not self.is_running():
            raise qubes.exc.QubesVMNotRunningError(self)
        if self.netvm is None:
            raise qubes.exc.QubesVMError(
                self, "netvm should not be {}".format(self.netvm)
            )
        check_ip_conflict(self.netvm, self, self.ip, self.ip6)

        if not self.netvm.is_running():  # pylint: disable=no-member
            # pylint: disable=no-member
            self.log.info("Starting NetVM ({0})".format(self.netvm.name))
            self.netvm.start()

        if self.is_paused():
            self.log.warning(
                "Deferred attaching libvirt net device because qube is paused"
            )
            return
        self._active_net = (self.netvm.qid, self.ip, self.ip6)
        self.netvm.reload_connected_ips()
        self.netvm.set_mapped_ip_info_for_vm(self)
        try:
            self.libvirt_domain.attachDevice(
                self.app.env.get_template("libvirt/devices/net.xml").render(
                    vm=self
                )
            )
        except Exception:
            self._active_net = None
            raise

    def detach_network(self):
        """Detach machine from it's netvm"""

        if not self.is_running():
            raise qubes.exc.QubesVMNotRunningError(self)
        deferred_from = self.features.get("deferred-netvm-original", None)
        if self.netvm is None and deferred_from is None:
            raise qubes.exc.QubesVMError(
                self, "netvm should not be {}".format(self.netvm)
            )

        # Properties extracted from libvirt_domain to support deferred netvm.
        root = lxml.etree.fromstring(self.libvirt_domain.XMLDesc())
        eth = root.find(".//interface[@type='ethernet']")

        if self.is_paused():
            self.log.warning(
                "Deferred detaching libvirt net device because qube is paused"
            )
            if deferred_from is not None or eth is None:
                return
            backend = eth.find("backenddomain")
            if backend is None:
                return
            backend_name = backend.get("name")
            if backend_name not in self.app.domains:
                return
            self.features["deferred-netvm-original"] = str(backend_name)
            return

        if eth is not None:
            self.libvirt_domain.detachDevice(lxml.etree.tostring(eth).decode())
        old_active = self._active_net
        self._active_net = None
        if old_active is not None:
            old_netvm = self._active_netvm(old_active[0])
            if old_netvm is not None and old_netvm.is_running():
                old_netvm.reload_connected_ips()
            self._restore_shared_ip_owners(old_netvm, *old_active[1:])

    def is_networked(self):
        """Check whether this VM can reach network (firewall notwithstanding).

        :returns: :py:obj:`True` if is machine can reach network, \
            :py:obj:`False` otherwise.
        :rtype: bool
        """

        if self.provides_network:
            return True

        return self.netvm is not None

    def reload_firewall_for_vm(self, vm):
        """Reload the firewall rules for the vm"""
        if not self.is_running():
            return

        eff_ip, eff_ip6 = effective_addresses_on(vm, self)
        for addr_family, ip in ((4, eff_ip), (6, eff_ip6)):
            if ip is None:
                continue
            entries = vm.firewall.qdb_entries(addr_family=addr_family)
            owner = find_active_ip_owner(self, vm, ip)
            if owner is not None:
                if not is_vm_active(vm):
                    # do not touch the rules of the qube using this address
                    self.log.warning(
                        "Not loading firewall of %s: address %s is used by "
                        "running qube %s",
                        vm.name,
                        ip,
                        owner.name,
                    )
                    continue
                # the rules of one of them would apply to both
                self.log.error(
                    "Running qubes %s and %s use the same address %s, "
                    "blocking its traffic",
                    vm.name,
                    owner.name,
                    ip,
                )
                entries = {"policy": "drop"}
            base_dir = "/qubes-firewall/{}/".format(ip)
            # remove old entries if any (but don't touch base empty entry - it
            # would trigger reload right away
            self.untrusted_qdb.rm(base_dir)
            # write new rules
            for key, value in entries.items():
                self.untrusted_qdb.write(base_dir + key, value)
            # signal its done
            self.untrusted_qdb.write(base_dir[:-1], "")

    def set_mapped_ip_info_for_vm(self, vm):
        """
        Set configuration to possibly hide real IP from the VM.
        This needs to be done before executing 'script'
        (`/etc/xen/scripts/vif-route-qubes`) in network providing VM
        """
        eff_ip, _ = effective_addresses_on(vm, self)
        if eff_ip is None:
            return
        owner = find_active_ip_owner(self, vm, eff_ip)
        if owner is not None and not is_vm_active(vm):
            self.log.warning(
                "Not setting mapped IP of %s: address %s is used by running "
                "qube %s",
                vm.name,
                eff_ip,
                owner.name,
            )
            return
        visible_ip = (
            vm.features.check_with_template("net.fake-ip", None) or eff_ip
        )
        # add info about remapped IPs (VM IP hidden from the VM itself)
        mapped_ip_base = "/mapped-ip/{}".format(eff_ip)
        if visible_ip:
            self.untrusted_qdb.write(
                mapped_ip_base + "/visible-ip", str(visible_ip)
            )
        else:
            self.untrusted_qdb.rm(mapped_ip_base + "/visible-ip")
        if vm.visible_gateway:
            self.untrusted_qdb.write(
                mapped_ip_base + "/visible-gateway", str(vm.visible_gateway)
            )
        else:
            self.untrusted_qdb.rm(mapped_ip_base + "/visible-gateway")

    def reload_connected_ips(self):
        """
        Update list of IPs possibly connected to this machine.
        This is used by qubes-firewall to implement anti-spoofing.
        """
        connected_ips = []
        connected_ips6 = []
        for vm in self.app.domains:
            active = getattr(vm, "_active_net", None)
            if (
                is_vm_active(vm)
                and active is not None
                and active[0] == self.qid
            ):
                ip4 = (
                    vm.features.check_with_template("net.fake-ip", None)
                    or active[1]
                )
                ip6 = active[2]
            elif getattr(vm, "netvm", None) is self:
                ip4 = vm.visible_ip
                ip6 = vm.visible_ip6
            else:
                continue
            if ip4 is not None:
                connected_ips.append(str(ip4))
            if ip6 is not None:
                connected_ips6.append(str(ip6))

        self.untrusted_qdb.write("/connected-ips", " ".join(connected_ips))
        self.untrusted_qdb.write("/connected-ips6", " ".join(connected_ips6))

    @qubes.events.handler("property-pre-reset:netvm")
    def on_property_pre_reset_netvm(self, event, name, oldvalue=None):
        """Sets the NetVM to default NetVM"""
        # pylint: disable=unused-argument
        # we are changing to default netvm
        newvalue = type(self).netvm.get_default(self)
        # check for netvm loop
        _setter_netvm(self, type(self).netvm, newvalue)
        if newvalue == oldvalue:
            return
        self.fire_event(
            "property-pre-set:netvm",
            pre_event=True,
            name="netvm",
            newvalue=newvalue,
            oldvalue=oldvalue,
        )

    @qubes.events.handler("property-reset:netvm")
    def on_property_reset_netvm(self, event, name, oldvalue=None):
        """Sets the NetVM to default NetVM"""
        # pylint: disable=unused-argument
        # we are changing to default netvm
        newvalue = self.netvm
        if newvalue == oldvalue:
            return
        self.fire_event(
            "property-set:netvm",
            name="netvm",
            newvalue=newvalue,
            oldvalue=oldvalue,
        )

    @qubes.events.handler("property-pre-set:netvm")
    def on_property_pre_set_netvm(self, event, name, newvalue, oldvalue=None):
        """Run sanity checks before setting a new NetVM"""
        # pylint: disable=unused-argument
        if newvalue is not None:
            if (
                not self.app.vmm.offline_mode
                and self.is_running()
                and not newvalue.is_running()
            ):
                raise qubes.exc.QubesVMNotStartedError(
                    newvalue,
                    "Cannot dynamically attach to stopped qube {!s}".format(
                        newvalue
                    ),
                )

        deferred_from = self.features.get("deferred-netvm-original", None)
        if self.is_paused():
            if deferred_from is None:
                self.features["deferred-netvm-original"] = getattr(
                    oldvalue, "name", ""
                )
            return

        # don't check oldvalue, because it's missing if it was default
        if deferred_from is None:
            if self.netvm is None:
                return
            if not (self.is_running() and self.netvm.is_running()):
                return

        self.detach_network()

    @qubes.events.handler("property-set:netvm")
    def on_property_set_netvm(self, event, name, newvalue, oldvalue=None):
        """Replaces the current NetVM with a new one and fires
        net-domain-connect event
        """
        # pylint: disable=unused-argument
        if oldvalue is not None and oldvalue.is_running():
            oldvalue.reload_connected_ips()
            if oldvalue is not newvalue and not self.is_paused():
                self._restore_shared_ip_owners(
                    oldvalue, *addresses_on(self, oldvalue)
                )

        if newvalue is None:
            return

        if newvalue.is_running():
            newvalue.reload_connected_ips()

        if self.is_running():
            # refresh only network-related entries to avoid resetting
            # unrelated QubesDB entries such as keyboard layout
            self.update_qdb_netvm_entries()
            if not self.is_paused():
                self.attach_network()

            newvalue.fire_event("net-domain-connect", vm=self)

    @qubes.events.handler("net-domain-connect")
    def on_net_domain_connect(self, event, vm):
        """Reloads the firewall config for vm"""
        # pylint: disable=unused-argument
        self.reload_firewall_for_vm(vm)

    @qubes.events.handler("property-pre-reset:ip", "property-pre-reset:ip6")
    def on_property_pre_reset_ip(self, event, name, oldvalue=None):
        """Refuse to go back to the automatic address of a qube that is not
        halted, if another such qube uses it on the same NetVM"""
        # pylint: disable=unused-argument
        if (
            self.netvm is None
            or self.property_is_default(name)
            or not is_vm_active(self)
        ):
            return
        check_ip_conflict(self.netvm, self, self.property_get_default(name))

    @qubes.events.handler("property-set:ip", "property-reset:ip")
    def on_property_set_ip(self, _event, name, newvalue=None, oldvalue=None):
        # pylint: disable=unused-argument
        if newvalue == oldvalue:
            return
        if self.provides_network:
            self.fire_event("property-reset:gateway", name="gateway")
        self.fire_event("property-reset:visible_ip", name="visible_ip")
        for vm in self.connected_vms:
            vm.fire_event(
                "property-reset:visible_gateway", name="visible_gateway"
            )

    @qubes.events.handler("property-set:ip6", "property-reset:ipv6")
    def on_property_set_ip6(self, _event, name, newvalue=None, oldvalue=None):
        # pylint: disable=unused-argument
        if newvalue == oldvalue:
            return
        if self.provides_network:
            self.fire_event("property-reset:gateway6", name="gateway6")
        self.fire_event("property-reset:visible_ip6", name="visible_ip6")
        for vm in self.connected_vms:
            vm.fire_event(
                "property-reset:visible_gateway6", name="visible_gateway6"
            )

    @qubes.events.handler("feature-pre-set:net.fake-ip")
    def on_feature_pre_set_net_fake_ip(
        self, event, name, newvalue, oldvalue=None
    ):
        # pylint: disable=unused-argument
        # format validation
        ipaddress.IPv4Address(newvalue)

    @qubes.events.handler("feature-pre-set:net.fake-gateway")
    def on_feature_pre_set_net_fake_gw(
        self, event, name, newvalue, oldvalue=None
    ):
        # pylint: disable=unused-argument
        # format validation
        ipaddress.IPv4Address(newvalue)

    @qubes.events.handler("feature-pre-set:net.fake-netmask")
    def on_feature_pre_set_net_fake_nm(
        self, event, name, newvalue, oldvalue=None
    ):
        # pylint: disable=unused-argument
        # format validation
        if not newvalue.isdigit():
            ipaddress.IPv4Address(newvalue)
        elif not 0 <= int(newvalue) <= 24:
            raise qubes.exc.QubesValueError("Invalid netmask value")

    @qubes.events.handler("feature-set:net.fake-ip")
    def on_feature_set_net_fake_ip(self, event, name, newvalue, oldvalue=None):
        # pylint: disable=unused-argument
        if oldvalue == newvalue:
            return
        self.fire_event("property-reset:visible_ip", name="visible_ip")
        for vm in self.connected_vms:
            vm.fire_event(
                "property-reset:visible_gateway", name="visible_gateway"
            )

    @qubes.events.handler("feature-set:ipv6")
    def on_feature_set_ipv6(self, event, name, newvalue, oldvalue=None):
        # pylint: disable=unused-argument
        if oldvalue == newvalue:
            return
        self.fire_event("property-reset:visible_ip6", name="visible_ip6")
        for vm in self.connected_vms:
            vm.fire_event(
                "property-reset:visible_gateway6", name="visible_gateway6"
            )

    @qubes.events.handler("property-set:provides_network")
    def on_property_set_provides(self, _event, name, newvalue, oldvalue=None):
        # pylint: disable=unused-argument
        if newvalue == oldvalue:
            return
        self.fire_event("property-reset:gateway", name="gateway")
        self.fire_event("property-reset:gateway6", name="gateway6")

    @qubes.events.handler("domain-qdb-create")
    def on_domain_qdb_create(self, event):
        """Fills the QubesDB with firewall entries."""
        # pylint: disable=unused-argument
        if not self.provides_network:
            return

        # Keep the following in sync with on_firewall_changed.
        self.reload_connected_ips()
        for vm in self.app.domains:
            active = getattr(vm, "_active_net", None)
            if vm.is_running() and (
                getattr(vm, "netvm", None) is self
                or (active is not None and active[0] == self.qid)
            ):
                self.set_mapped_ip_info_for_vm(vm)
                self.reload_firewall_for_vm(vm)

    @qubes.events.handler("firewall-changed")
    def on_firewall_changed(self, event, **kwargs):
        """Reloads the firewall if vm is running and has a NetVM assigned"""
        # pylint: disable=unused-argument
        if not self.is_running():
            return
        active = self._active_net
        target_netvm = (
            self._active_netvm(active[0]) if active is not None else self.netvm
        )
        if target_netvm is not None:
            target_netvm.reload_firewall_for_vm(self)

    @qubes.events.handler("domain-pre-spawn")
    def on_pre_spawn(self, event, **kwargs):
        """Prepare qubesdb in netvm entries before relevant interface
        is created"""
        # pylint: disable=unused-argument
        if self.netvm:
            for addr in (self.ip, self.ip6):
                owner = find_active_ip_owner(self.netvm, self, addr)
                if owner is not None:
                    self.log.warning(
                        "Address %s is already used by running qube %s on %s",
                        addr,
                        owner.name,
                        self.netvm.name,
                    )
                    raise qubes.exc.QubesVMError(
                        self,
                        "Cannot start qube {!s}: address {!s} is already used "
                        "by another running qube on {!s}".format(
                            self, addr, self.netvm
                        ),
                    )
            self._active_net = (self.netvm.qid, self.ip, self.ip6)
            self.netvm.reload_connected_ips()
            self.netvm.set_mapped_ip_info_for_vm(self)
            self.netvm.reload_firewall_for_vm(self)  # pylint: disable=no-member

    # CORE2: swallowed get_firewall_conf, write_firewall_conf,
    # get_firewall_defaults
    @property
    def firewall(self):
        if self._firewall is None:
            self._firewall = qubes.firewall.Firewall(self)
        return self._firewall
