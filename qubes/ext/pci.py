#
# The Qubes OS Project, https://www.qubes-os.org/
#
# Copyright (C) 2016  Marek Marczykowski-Górecki
#                                   <marmarek@invisiblethingslab.com>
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

"""Qubes PCI Extensions"""

import functools
import os
import re
import string
import subprocess
from typing import Optional, List, Dict, Iterator

import libvirt
import lxml
import lxml.etree

import qubes.device_protocol
import qubes.devices
import qubes.ext
from qubes.device_protocol import AssignmentMode, Port, UnknownDevice
from qubes.exc import DeviceNotFound
from qubes.utils import sbdf_to_path, path_to_sbdf, is_pci_path

#: cache of PCI device classes
pci_classes = None


#: emit warning on unsupported device only once
unsupported_devices_warned = set()


class UnsupportedDevice(Exception):
    def __init__(self, dev_id, reason=None):
        super().__init__(f"{dev_id}: {reason}")
        self.dev_id = dev_id
        self.reason = reason


def load_pci_classes():
    """List of known device classes, subclasses and programming interfaces."""
    # Syntax:
    # C class       class_name
    #       subclass        subclass_name           <-- single tab
    #               prog-if  prog-if_name   <-- two tabs
    result = {}
    with open(
        "/usr/share/hwdata/pci.ids", encoding="utf-8", errors="ignore"
    ) as pciids:
        class_id = None
        subclass_id = None
        for line in pciids.readlines():
            line = line.rstrip()
            if not line:
                continue
            first_two_chars = line[:2]
            if (
                first_two_chars == "\t\t"
                and class_id is not None
                and subclass_id is not None
            ):
                progif_id, _, class_name = line[2:].split(" ", 2)
                result[class_id + subclass_id + progif_id] = class_name
            elif first_two_chars[0] == "\t" and class_id:
                subclass_id, _, class_name = line[1:].split(" ", 2)
                # store both prog-if specific entry and generic one
                result[class_id + subclass_id + "00"] = class_name
                result[class_id + subclass_id] = class_name
            elif first_two_chars == "C ":
                _, class_id, _, class_name = line.split(" ", 3)
                result[class_id + "0000"] = class_name
                result[class_id + "00"] = class_name
                subclass_id = None

    return result


def pcidev_class(dev_xmldesc):
    class_id = pcidev_interface(dev_xmldesc)
    if not qubes.ext.pci.pci_classes:
        qubes.ext.pci.pci_classes = load_pci_classes()
    try:
        # ignore prog-if
        return qubes.ext.pci.pci_classes[class_id[0:4]]
    except KeyError:
        return "unknown"


def pcidev_interface(dev_xmldesc):
    class_id = dev_xmldesc.xpath("capability[@type='pci']/class/text()")[0]
    if class_id.startswith("0x"):
        class_id = class_id[2:]
    return class_id


def attached_devices(app):
    """Return map device->domain-name for all currently attached devices"""

    # Libvirt do not expose nice API to query where the device is
    # attached. The only way would be to query _all_ the domains (
    # each with separate libvirt call) and look if the device is
    # there. Horrible waste of resources.
    # Instead, do this on much lower level - xenstore info for
    # xen-pciback driver, where we get all the info at once

    xs = app.vmm.xs
    devices = {}
    for domid in xs.ls("", "backend/pci") or []:
        for devid in xs.ls("", "backend/pci/" + domid) or []:
            devpath = "backend/pci/" + domid + "/" + devid
            domain_name = xs.read("", devpath + "/domain")
            try:
                domain = app.domains[domain_name]
            except KeyError:
                # unknown domain - maybe from another qubes.xml?
                continue
            devnum = xs.read("", devpath + "/num_devs")
            for dev in range(int(devnum)):
                dbdf = xs.read("", devpath + "/dev-" + str(dev))
                bdf = dbdf[len("0000:") :]
                devices[bdf.replace(":", "_")] = domain

    return devices


def _device_desc(hostdev_xml):
    return "{devclass}: {vendor} {product}".format(
        devclass=pcidev_class(hostdev_xml),
        vendor=hostdev_xml.findtext("capability/vendor"),
        product=hostdev_xml.findtext("capability/product"),
    )


class PCIDevice(qubes.device_protocol.DeviceInfo):
    # pylint: disable=too-few-public-methods
    regex = re.compile(
        r"\A((?P<segment>[0-9a-f]{4})[_:])?(?P<bus>[0-9a-f]{2})[_:]"
        r"(?P<device>[0-9a-f]{2})\.(?P<function>[0-9a-f])\Z"
    )
    _libvirt_regex = re.compile(
        r"\Apci_(?P<segment>[0-9a-f]{4})_(?P<bus>[0-9a-f]{2})_"
        r"(?P<device>[0-9a-f]{2})_(?P<function>[0-9a-f])\Z"
    )

    SUPPORTED_ASSIGNMENT_MODES = frozenset({AssignmentMode.REQUIRED})

    def __init__(self, port: Port, libvirt_name=None):
        if libvirt_name:
            dev_match = self._libvirt_regex.match(libvirt_name)
            if not dev_match:
                raise UnsupportedDevice(libvirt_name)
            port_id = sbdf_to_path(libvirt_name)
            if not port_id:
                raise UnsupportedDevice(
                    libvirt_name, "failed to resolve PCI path"
                )
            port = Port(
                backend_domain=port.backend_domain,
                port_id=port_id,
                devclass="pci",
            )
        self._hostdev_details_xmldesc = None

        super().__init__(port)

        if is_pci_path(port.port_id):
            sbdf = path_to_sbdf(port.port_id)
        else:
            sbdf = port.port_id
        if sbdf is None:
            raise DeviceNotFound(port.port_id)
        dev_match = self.regex.match(sbdf)
        if not dev_match:
            raise ValueError(
                "Invalid device identifier: {!r} (sbdf: {!r})".format(
                    port.port_id, sbdf
                )
            )

        self.data["sbdf"] = sbdf

        for group in self.regex.groupindex:
            setattr(self, group, dev_match.group(group))
        if getattr(self, "segment") is None:
            self.segment = "0000"

        # lazy loading
        self._description: Optional[str] = None
        self._vendor_id: Optional[str] = None
        self._product_id: Optional[str] = None

    @property
    def vendor(self) -> str:
        """
        Device vendor from local database `/usr/share/hwdata/pci.ids`

        Could be empty string or "unknown".

        Lazy loaded.
        """
        if self._vendor is None:
            result = self._load_desc()["vendor"]
        else:
            result = self._vendor
        return result

    @property
    def product(self) -> str:
        """
        Device name from local database `/usr/share/hwdata/usb.ids`

        Could be empty string or "unknown".

        Lazy loaded.
        """
        if self._product is None:
            result = self._load_desc()["product"]
        else:
            result = self._product
        return result

    def hostdev_details_xmldesc(self) -> str:
        if self._hostdev_details_xmldesc is None:
            assert self.backend_domain
            assert self.libvirt_name
            self._hostdev_details_xmldesc = (
                self.backend_domain.app.vmm.libvirt_conn.nodeDeviceLookupByName(
                    self.libvirt_name
                ).XMLDesc()
            )
        assert self._hostdev_details_xmldesc
        return self._hostdev_details_xmldesc

    @property
    def interfaces(self) -> List[qubes.device_protocol.DeviceInterface]:
        """
        List of device interfaces.

        Every device should have at least one interface.
        """
        if self._interfaces is None and self.backend_domain:
            if self.backend_domain.app.vmm.offline_mode:
                # don't cache this value
                return [
                    qubes.device_protocol.DeviceInterface(
                        "******", devclass="pci"
                    )
                ]
            interface_encoding = pcidev_interface(
                lxml.etree.fromstring(self.hostdev_details_xmldesc())
            )
            self._interfaces = [
                qubes.device_protocol.DeviceInterface(
                    interface_encoding, devclass="pci"
                )
            ]
        return self._interfaces or []

    @property
    def parent_device(self) -> Optional[qubes.device_protocol.DeviceInfo]:
        """
        The parent device, if any.

        PCI device has no parents.
        """
        return None

    @property
    def libvirt_name(self):
        # pylint: disable=no-member
        # noinspection PyUnresolvedReferences
        return f"pci_{self.segment}_{self.bus}_{self.device}_{self.function}"

    @property
    def description(self):
        if self._description is None:
            self._description = _device_desc(
                lxml.etree.fromstring(self.hostdev_details_xmldesc())
            )

        return self._description

    @property  # type: ignore[misc]
    def device_id(self) -> str:
        """
        Get identification of the device not related to port.
        """
        allowed_chars = string.digits + string.ascii_letters + "-_."
        if self._vendor_id is None:
            vendor_id = self._load_desc()["vendor ID"]
            self._vendor_id = "".join(
                c if c in set(allowed_chars) else "_" for c in vendor_id
            )
        if self._product_id is None:
            product_id = self._load_desc()["product ID"]
            self._product_id = "".join(
                c if c in set(allowed_chars) else "_" for c in product_id
            )
        interfaces = "".join(repr(ifc) for ifc in self.interfaces)
        serial = self._serial if self._serial else ""
        return f"{self._vendor_id}:{self._product_id}:{serial}:{interfaces}"

    def _load_desc(self) -> Dict[str, str]:
        unknown = "unknown"
        result = {
            "vendor": unknown,
            "vendor ID": "0000",
            "product": unknown,
            "product ID": "0000",
            "manufacturer": unknown,
            "name": unknown,
            "serial": unknown,
        }

        if (
            not self.backend_domain
            or not self.backend_domain.is_running()
            or self.backend_domain.app.vmm.offline_mode
        ):
            # don't cache these values
            return result

        # Data successfully loaded, cache these values
        hostdev_xml = lxml.etree.fromstring(self.hostdev_details_xmldesc())

        self._vendor = result["vendor"] = (
            hostdev_xml.findtext("capability/vendor") or unknown
        )
        self._product = result["product"] = (
            hostdev_xml.findtext("capability/product") or unknown
        )

        vendor = hostdev_xml.xpath("//vendor/@id") or []
        if vendor and isinstance(vendor, List):
            self._vendor_id = result["vendor ID"] = str(vendor[0])
        product = hostdev_xml.xpath("//product/@id") or []
        if product and isinstance(product, List):
            self._product_id = result["product ID"] = str(product[0])
        return result

    @property
    def frontend_domain(self):
        # TODO: cache this
        all_attached = attached_devices(self.backend_domain.app)
        return all_attached.get(self.port_id, None)


class PCIDeviceExtension(qubes.ext.Extension):
    def __init__(self):
        super().__init__()
        # lazy load this
        self.pci_classes = {}
        self._all_devices = []
        self._attached = {}

    @qubes.ext.handler("device-list:pci")
    def on_device_list_pci(self, vm, event):
        # pylint: disable=unused-argument
        # only dom0 exposes PCI devices
        if vm.qid != 0:
            return

        if self._all_devices:
            yield from self._all_devices
            return

        devices = []
        for libvirt_name in vm.app.vmm.libvirt_conn.listDevices("pci"):
            try:
                dev = PCIDevice(
                    Port(backend_domain=vm, port_id=None, devclass="pci"),
                    libvirt_name=libvirt_name,
                )
                yield dev
                devices.append(dev)
            except UnsupportedDevice as e:
                if libvirt_name not in unsupported_devices_warned:
                    vm.log.warning(
                        "Unsupported device: %s (%s)", libvirt_name, e.reason
                    )
                    unsupported_devices_warned.add(libvirt_name)
            except DeviceNotFound:
                # libvirt still lists a device that is gone from sysfs
                continue
        # cache only a complete list
        self._all_devices = devices

    @qubes.ext.handler("device-get:pci")
    def on_device_get_pci(self, vm, event, port_id):
        # pylint: disable=unused-argument
        if not vm.app.vmm.offline_mode:
            yield _cache_get(vm, port_id)

    @qubes.ext.handler(
        "device-attach:pci", "device-detach:pci", "domain-shutdown"
    )
    def on_attached_changed(self, vm, event, **kwargs):
        # pylint: disable=unused-argument
        # read the attached devices from libvirt at the next listing;
        # assignments can also change while the qube is halted
        self._attached.pop(vm, None)

    @qubes.ext.handler("device-list-attached:pci")
    def on_device_list_attached(
        self, vm, event, **kwargs
    ) -> Iterator[tuple[qubes.device_protocol.DeviceInfo, dict]]:
        # pylint: disable=unused-argument
        if not vm.is_running() or isinstance(vm, qubes.vm.adminvm.AdminVM):
            return

        if vm in self._attached:
            yield from self._attached[vm]
            return

        listed: list[tuple[qubes.device_protocol.DeviceInfo, dict]] = []
        xml_desc = lxml.etree.fromstring(vm.libvirt_domain.XMLDesc())

        for hostdev in xml_desc.findall(
            "devices/hostdev[@type='pci']/source/address"
        ):
            attrib = hostdev.attrib
            segment = attrib["domain"][2:]
            bus = attrib["bus"][2:]
            device = attrib["slot"][2:]
            function = attrib["function"][2:]
            assert isinstance(segment, str)
            assert isinstance(bus, str)
            assert isinstance(device, str)
            assert isinstance(function, str)

            libvirt_name = "pci_{segment}_{bus}_{device}_{function}".format(
                segment=segment,
                bus=bus,
                device=device,
                function=function,
            )
            dev: qubes.device_protocol.DeviceInfo
            try:
                dev = PCIDevice(
                    Port(
                        backend_domain=vm.app.domains[0],
                        port_id=None,
                        devclass="pci",
                    ),
                    libvirt_name=libvirt_name,
                )
            except DeviceNotFound as e:
                # removed while attached
                dev = UnknownDevice(
                    Port(vm.app.domains[0], e.args[0], "pci"),
                )
            yield dev, {}
            listed.append((dev, {}))
        # cache only a complete list
        self._attached[vm] = listed

    @qubes.ext.handler("device-pre-attach:pci")
    def on_device_pre_attached_pci(self, vm, event, device, options):
        # pylint: disable=unused-argument
        sbdf = path_to_sbdf(device.port_id)
        if sbdf is None or not os.path.exists(f"/sys/bus/pci/devices/{sbdf}"):
            raise qubes.exc.QubesException(
                "Invalid PCI device: {}".format(device.port_id)
            )

        if isinstance(vm, qubes.vm.adminvm.AdminVM):
            raise qubes.exc.QubesException("Can't attach PCI device to dom0")

        if vm.virt_mode == "pvh":
            raise qubes.exc.QubesException(
                "Can't attach PCI device to VM in pvh mode"
            )

        if not vm.is_running():
            return

        try:
            device = _cache_get(device.backend_domain, device.port_id)
            self.bind_pci_to_pciback(vm.app, device)
            vm.libvirt_domain.attachDevice(
                vm.app.env.get_template("libvirt/devices/pci.xml").render(
                    device=device,
                    vm=vm,
                    options=options,
                    power_mgmt=vm.app.domains[0].features.get(
                        "suspend-s0ix", False
                    ),
                )
            )
        except subprocess.CalledProcessError as e:
            vm.log.exception(
                "Failed to attach PCI device {!r} on the fly,"
                " changes will be seen after VM restart.".format(
                    device.port_id
                ),
                e,
            )

    @qubes.ext.handler("device-pre-detach:pci")
    async def on_device_pre_detached_pci(self, vm, event, port):
        # pylint: disable=unused-argument
        if not vm.is_running():
            return

        # this cannot be converted to general API, because there is no
        # provision in libvirt for extracting device-side BDF; we need it for
        # qubes.DetachPciDevice, which unbinds driver, not to oops the kernel

        device = _cache_get(port.backend_domain, port.port_id)
        if isinstance(device, UnknownDevice):
            raise qubes.exc.QubesException(
                "PCI device {!s} is missing, cannot detach".format(port)
            )
        with subprocess.Popen(
            ["xl", "pci-list", str(vm.xid)], stdout=subprocess.PIPE
        ) as p:
            result = p.communicate()[0].decode()
        m = re.search(
            r"^(\d+.\d+)\s+{}$".format(device.data["sbdf"]),
            result,
            flags=re.MULTILINE,
        )
        if not m:
            vm.log.error("Device %s already detached", device.port_id)
            return
        vmdev = m.group(1)
        try:
            await vm.run_service_for_stdio(
                "qubes.DetachPciDevice",
                user="root",
                input="00:{}".format(vmdev).encode(),
            )
            vm.libvirt_domain.detachDevice(
                vm.app.env.get_template("libvirt/devices/pci.xml").render(
                    device=device,
                    vm=vm,
                    power_mgmt=vm.app.domains[0].features.get(
                        "suspend-s0ix", False
                    ),
                )
            )
        except (subprocess.CalledProcessError, libvirt.libvirtError) as e:
            vm.log.exception(
                "Failed to detach PCI device {!r} on the fly,"
                " changes will be seen after VM restart.".format(
                    device.port_id
                ),
                e,
            )
            raise

    @qubes.ext.handler("domain-pre-start")
    def on_domain_pre_start(self, vm, _event, **_kwargs):
        # Bind pci devices to pciback driver
        for assignment in vm.devices["pci"].get_assigned_devices():
            for device in assignment.devices:
                if isinstance(device, UnknownDevice):
                    raise qubes.exc.QubesException(
                        "PCI device {!s} is not available".format(device.port)
                    )
                self.bind_pci_to_pciback(vm.app, device)

    @staticmethod
    def bind_pci_to_pciback(app, device):
        """Bind PCI device to pciback driver.

        :param qubes.devices.PCIDevice device: device to attach

        Devices should be unbound from their normal kernel drivers and bound to
        the dummy driver, which allows for attaching them to a domain.
        """
        try:
            node = app.vmm.libvirt_conn.nodeDeviceLookupByName(
                device.libvirt_name
            )
        except libvirt.libvirtError as e:
            if e.get_error_code() == libvirt.VIR_ERR_NO_NODE_DEVICE:
                raise qubes.exc.QubesException(
                    "PCI device {!s} does not exist".format(device)
                )
            raise

        try:
            node.dettach()
        except libvirt.libvirtError as e:
            if e.get_error_code() == libvirt.VIR_ERR_INTERNAL_ERROR:
                # allreaddy dettached
                pass
            else:
                raise

    @qubes.ext.handler("qubes-close", system=True)
    def on_app_close(self, app, event):
        # pylint: disable=unused-argument
        _cache_get.cache_clear()
        self._all_devices = []
        self._attached.clear()


# FIXME: needs to be smarter when pci-hotplug arrives
@functools.lru_cache(maxsize=None)
def _cache_get(vm, port_id):
    """Caching wrapper around `PCIDevice(vm, port_id)`."""
    try:
        dev = PCIDevice(Port(vm, port_id, "pci"))
    except DeviceNotFound:
        dev = UnknownDevice(Port(vm, port_id, "pci"))
    return dev
