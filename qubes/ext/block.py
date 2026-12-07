# -*- encoding: utf8 -*-
#
# The Qubes OS Project, http://www.qubes-os.org
#
# Copyright (C) 2017 Marek Marczykowski-Górecki
#                               <marmarek@invisiblethingslab.com>
# Copyright (C) 2024 Piotr Bartman-Szwarc <prbartman@invisiblethingslab.com>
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

"""Qubes block devices extensions"""

import asyncio
import re
import string
import sys
from typing import Optional, List

import lxml.etree

import qubes.device_protocol
import qubes.devices
import qubes.exc
import qubes.ext
from qubes.devices import Port
from qubes.ext import utils
from qubes.storage import Storage
from qubes.vm.qubesvm import QubesVM
from qubes.vm.remotevm import RemoteVM

name_re = re.compile(r"\A[a-z0-9-]{1,12}\Z")
device_re = re.compile(r"\A[a-z0-9/-]{1,64}\Z")
# FIXME: any better idea of desc_re?
desc_re = re.compile(r"\A.{1,255}\Z")
mode_re = re.compile(r"\A[rw]\Z")

SYSTEM_DISKS = ("xvda", "xvdb", "xvdc")
# xvdd is considered system disk only if vm.kernel is set
SYSTEM_DISKS_DOM0_KERNEL = SYSTEM_DISKS + ("xvdd",)


class BlockDevice(qubes.device_protocol.DeviceInfo):
    SUPPORTED_ASSIGNMENT_MODES = frozenset(
        {
            qubes.device_protocol.AssignmentMode.MANUAL,
            qubes.device_protocol.AssignmentMode.ASK,
            qubes.device_protocol.AssignmentMode.AUTO,
            qubes.device_protocol.AssignmentMode.REQUIRED,
        }
    )
    FORCE_SUPPORTED = True
    # a class whose devices expose block devices goes here
    PARENT_CLASSES = ("block", "usb")
    LOCAL_USAGE = True

    def __init__(
        self, port: qubes.device_protocol.Port, exported: Optional[bool] = None
    ):
        if port.devclass != "block":
            raise qubes.exc.QubesValueError(
                f"Incompatible device class for input port: {port.devclass}"
            )

        # init parent class
        super().__init__(port)

        # lazy loading
        self._mode: Optional[str] = None
        self._size: Optional[int] = None
        self._interface_num: Optional[str] = None
        # optimization: when listing, we calculate it once and pass it here to
        #  avoid lazy evaluation later for each device.
        #  busy = exported OR used
        self._exported = exported

    @property
    def name(self):
        """
        The name of the device it introduced itself with.

        Could be empty string or "unknown".
        """
        if self._name is None:
            name, _ = self._load_lazily_name_and_serial()
            return name
        return self._name

    @property
    def serial(self) -> str:
        """
        The serial number of the device it introduced itself with.

        Could be empty string or "unknown".

        Override this method to return proper name directly from device itself.
        """
        if self._serial is None:
            _, serial = self._load_lazily_name_and_serial()
            return serial
        return self._serial

    def _load_lazily_name_and_serial(self):
        if not self.backend_domain.is_running():
            return "unknown", "unknown"
        untrusted_desc = self.backend_domain.untrusted_qdb.read(
            f"/qubes-block-devices/{self.port_id}/desc"
        )
        if not untrusted_desc:
            return "unknown", "unknown"
        desc = BlockDevice._sanitize(
            untrusted_desc, string.ascii_letters + string.digits + "()+,-.:=_/ "
        )
        model, _, label = desc.partition(" ")
        if model:
            serial = self._serial = model.replace("_", " ").strip()
        else:
            serial = "unknown"
        # label: '(EXAMPLE)' or '()'
        if label[1:-1]:
            name = self._name = label.replace("_", " ")[1:-1].strip()
        else:
            name = "unknown"
        return name, serial

    @property
    def manufacturer(self) -> str:
        if self.parent_device is not None:
            return f"sub-device of {self.parent_device.port}"
        return f"hosted by {self.backend_domain!s}"

    @property
    def mode(self):
        """Device mode, either 'w' for read-write, or 'r' for read-only"""
        if self._mode is None:
            if not self.backend_domain.is_running():
                return "w"
            untrusted_mode = self.backend_domain.untrusted_qdb.read(
                "/qubes-block-devices/{}/mode".format(self.port_id)
            )
            if untrusted_mode is None:
                self._mode = "w"
            elif untrusted_mode not in (b"w", b"r"):
                self.backend_domain.log.warning(
                    "Device {} has invalid mode".format(self.port_id)
                )
                self._mode = "w"
            else:
                self._mode = untrusted_mode.decode()
        return self._mode

    @property
    def size(self):
        """Device size in bytes"""
        if self._size is None:
            if not self.backend_domain.is_running():
                return None
            untrusted_size = self.backend_domain.untrusted_qdb.read(
                "/qubes-block-devices/{}/size".format(self.port_id)
            )
            if untrusted_size is None:
                self._size = 0
            # more than 20 digits doesn't fit in 64 bits
            elif not untrusted_size.isdigit() or len(untrusted_size) > 20:
                self.backend_domain.log.warning(
                    "Device {} has invalid size".format(self.port_id)
                )
                self._size = 0
            else:
                self._size = int(untrusted_size)
        return self._size

    def serialize(self) -> bytes:
        """
        Serialize an object to be transmitted via Qubes API.

        Add the size to the generic device properties.
        """
        properties = super().serialize()
        size = self.size
        if size is not None:
            properties += (
                b" "
                + qubes.device_protocol.DeviceSerializer.pack_property(
                    "_size", str(size)
                )
            )
        return properties

    @property
    def device_node(self):
        """Device node in backend domain"""
        return "/dev/" + self.port_id.replace("_", "/")

    @property
    def interfaces(self) -> List[qubes.device_protocol.DeviceInterface]:
        """
        List of device interfaces.

        Every device should have at least one interface.
        """
        return [qubes.device_protocol.DeviceInterface("******", "block")]

    @property
    def parent_device(self) -> Optional[qubes.device_protocol.DeviceInfo]:
        """
        The parent device, if any.

        If the device is part of another device (e.g., it's a single
        partition of an usb stick), the parent device id should be here.
        """
        if self._parent is None:
            if not self.backend_domain or not self.backend_domain.is_running():
                return None
            untrusted_parent_info = self.backend_domain.untrusted_qdb.read(
                f"/qubes-block-devices/{self.port_id}/parent"
            )
            if untrusted_parent_info is None:
                return None
            # '4-4.1:1.0' -> parent_ident='4-4.1', interface_num='1.0'
            # 'sda' -> parent_ident='sda', interface_num=''
            parent_ident, sep, interface_num = self._sanitize(
                untrusted_parent_info
            ).partition(":")
            if not parent_ident:
                return None
            devclass = self._parent_devclass()
            if devclass is None:
                # old backend, best effort
                if sep == ":" or re.match(r"^\d+-", parent_ident):
                    devclass = "usb"
                else:
                    devclass = "block"
            try:
                self._parent = self.backend_domain.devices[devclass][
                    parent_ident
                ]
            except KeyError:
                self._parent = qubes.device_protocol.UnknownDevice(
                    qubes.device_protocol.Port(
                        self.backend_domain, parent_ident, devclass=devclass
                    )
                )
            self._interface_num = interface_num
        return self._parent

    @property
    def attachment(self) -> Optional[QubesVM]:
        """
        Warning: this property is time-consuming, do not run in loop!
        """
        if not self.backend_domain or not self.backend_domain.is_running():
            return None
        for vm in self.backend_domain.app.domains:
            if not vm.is_running() or not hasattr(vm, "libvirt_domain"):
                continue
            if self._is_attached_to(vm):
                return vm

        return None

    def _is_attached_to(self, vm):
        xml_desc = lxml.etree.fromstring(vm.libvirt_domain.XMLDesc())

        for disk in xml_desc.findall("devices/disk[source][@type='block']"):
            backend_domain, port_id = _try_get_block_device_info(vm.app, disk)

            if backend_domain.name != self.backend_domain.name:
                continue

            if self.port_id == port_id:
                return True
        return False

    @property
    def busy(self) -> bool:
        """
        Is this device busy?  A device is considered busy if it or any of
        its children is in use: attached to a VM or used locally in the
        backend VM (mounted or part of a device-mapper), or if one of its
        ancestors is attached.
        """
        if self._busy is None:
            if not self.backend_domain or not self.backend_domain.is_running():
                # don't cache this value
                return False

            exported = self._exported
            if exported is None:
                # expensive
                busy_ports = self.backend_domain.devices.busy_ports()
                exported = self.port_id in busy_ports.get("block", ())
            if exported:
                self._busy = True
                return self._busy

            untrusted_used = self.backend_domain.untrusted_qdb.read(
                f"/qubes-block-devices/{self.port_id}/used"
            )
            if (
                untrusted_used is None
                and self.backend_domain.devices["block"].usage_tracking
            ):
                # The backend says it maintains the markers, yet this device
                # is listed without one. Something fails => refuse.
                self.backend_domain.log.warning(
                    "Unknown status of device %s", self.port_id
                )
                self._busy = True
            else:
                self._busy = qubes.devices.qbool_untrusted_used(
                    untrusted_used, self.backend_domain.log
                )
        return self._busy

    @property  # type: ignore[misc]
    def device_id(self) -> str:
        """
        Get identification of a device not related to port.
        """
        parent_identity = ""
        p = self.parent_device
        if p is not None and p.backend_domain:
            p_info = p.backend_domain.devices[p.devclass][p.port_id]
            parent_identity = p_info.device_id
            if p.devclass == "usb":
                parent_identity = f"{parent_identity}"
        if self._interface_num:
            # device interface number (not partition)
            self_id = self._interface_num
        else:
            self_id = str(self._get_possible_partition_number())
        return f"{parent_identity}:{self_id}"

    def _get_possible_partition_number(self) -> Optional[int]:
        """
        If the device is partition return partition number.

        The behavior is undefined for the rest block devices.
        """
        # partition number: 'xxxxx12' -> '12' (partition)
        numbers = re.findall(r"\d+$", self.port_id)
        return int(numbers[-1]) if numbers else None

    def _parent_devclass(self) -> Optional[str]:
        if not self.backend_domain:
            return None
        untrusted_devclass = self.backend_domain.untrusted_qdb.read(
            f"/qubes-block-devices/{self.port_id}/parent_devclass"
        )
        if not untrusted_devclass:
            return None
        untrusted_devclass = untrusted_devclass.decode(
            "ascii", errors="replace"
        )
        if untrusted_devclass not in self.PARENT_CLASSES:
            self.backend_domain.log.warning(
                "Device %s has invalid parent device class", self.port_id
            )
            return None
        return untrusted_devclass

    @staticmethod
    def _sanitize(
        untrusted_parent: bytes,
        safe_chars: str = string.ascii_letters
        + string.digits
        + string.punctuation,
    ) -> str:
        untrusted_device_desc = untrusted_parent.decode(
            "ascii", errors="ignore"
        )
        return "".join(
            c if c in set(safe_chars) else "_" for c in untrusted_device_desc
        )


def _try_get_block_device_info(app, disk):
    backend_domain_node = disk.find("backenddomain")
    if backend_domain_node is not None:
        backend_domain = app.domains[backend_domain_node.get("name")]
    else:
        backend_domain = app.domains[0]

    dev_path_node = disk.find("source")
    dev_path = dev_path_node.get("dev")

    if dev_path.startswith("/dev/"):
        port_id = dev_path[len("/dev/") :]
    else:
        port_id = dev_path

    port_id = port_id.replace("/", "_")

    return backend_domain, port_id


class BlockDeviceExtension(qubes.ext.Extension):
    @qubes.ext.handler("domain-init", "domain-load")
    def on_domain_init_load(self, vm, event):
        """Initialize watching for changes"""
        # pylint: disable=unused-argument
        vm.watch_qdb_path("/qubes-block-devices")
        if vm.app.vmm.offline_mode:
            self.devices_cache[vm.name] = {}
            return
        if event == "domain-load":
            # avoid building a cache on domain-init, as it isn't fully set yet,
            # and definitely isn't running yet
            device_attachments = self.get_device_attachments(vm)
            current_devices = dict(
                (dev.port_id, device_attachments.get(dev.port_id, None))
                for dev in self.on_device_list_block(vm, None)
            )
            self.devices_cache[vm.name] = current_devices
        else:
            self.devices_cache[vm.name] = {}

    @qubes.ext.handler("domain-qdb-change:/qubes-block-devices")
    def on_qdb_change(self, vm, event, path):
        """A change in QubesDB means a change in a device list."""
        # pylint: disable=unused-argument
        device_attachments = self.get_device_attachments(vm)
        current_devices = dict(
            (dev.port_id, device_attachments.get(dev.port_id, None))
            for dev in self.on_device_list_block(vm, None)
        )
        utils.device_list_change(self, current_devices, vm, path, BlockDevice)

    @staticmethod
    def get_device_attachments(vm_):
        result = {}
        for vm in vm_.app.domains:
            if not vm.is_running() or isinstance(vm, RemoteVM):
                continue

            if vm.app.vmm.offline_mode:
                return result

            xml_desc = lxml.etree.fromstring(vm.libvirt_domain.XMLDesc())

            for disk in xml_desc.findall("devices/disk[source][@type='block']"):
                backend_domain, port_id = _try_get_block_device_info(
                    vm.app, disk
                )
                if backend_domain != vm_:
                    continue

                result[port_id] = vm
        return result

    @staticmethod
    def device_get(vm, port_id, exported=None):
        """
        Read information about a device from QubesDB

        :param vm: backend VM object
        :param port_id: port identifier
        :param exported: is this port, or anything below it, attached to a VM;
            left unset, the device works it out itself
        :returns BlockDevice
        """

        untrusted_qubes_device_attrs = vm.untrusted_qdb.list(
            "/qubes-block-devices/{}/".format(port_id)
        )
        if not untrusted_qubes_device_attrs:
            return None
        return BlockDevice(
            Port(backend_domain=vm, port_id=port_id, devclass="block"),
            exported=exported,
        )

    @qubes.ext.handler("device-list:block")
    def on_device_list_block(self, vm, event):
        # pylint: disable=unused-argument

        if not vm.is_running():
            return
        untrusted_qubes_devices = vm.untrusted_qdb.list("/qubes-block-devices/")
        untrusted_idents = set(
            untrusted_path.split("/", 3)[2]
            for untrusted_path in untrusted_qubes_devices
        )
        # optimization: one call for the whole listing
        busy_ports = vm.devices.busy_ports().get("block", ())
        for untrusted_ident in untrusted_idents:
            if not name_re.match(untrusted_ident):
                msg = (
                    "%s vm's device path name contains unsafe characters. "
                    "Skipping it."
                )
                vm.log.warning(msg % vm.name)
                continue

            port_id = untrusted_ident

            device_info = self.device_get(
                vm, port_id, exported=port_id in busy_ports
            )
            if device_info:
                yield device_info

    @qubes.ext.handler("device-get:block")
    def on_device_get_block(self, vm, event, port_id):
        # pylint: disable=unused-argument
        if not vm.is_running():
            return
        if not vm.app.vmm.offline_mode:
            device_info = self.device_get(vm, port_id)
            if device_info:
                yield device_info

    @qubes.ext.handler("device-list-attached:block")
    def on_device_list_attached(self, vm, event, **kwargs):
        # pylint: disable=unused-argument
        if not vm.is_running():
            return

        system_disks = SYSTEM_DISKS
        if getattr(vm, "kernel", None):
            system_disks = SYSTEM_DISKS_DOM0_KERNEL
        xml_desc = lxml.etree.fromstring(vm.libvirt_domain.XMLDesc())

        for disk in xml_desc.findall(
            "devices/disk[source][target][@type='block']"
        ):
            backend_domain, port_id = _try_get_block_device_info(vm.app, disk)
            target_node = disk.find("target")
            frontend_dev = target_node.get("dev")
            if not frontend_dev:
                continue
            if frontend_dev in system_disks:
                continue

            options = {}
            read_only_node = disk.find("readonly")
            if read_only_node is not None:
                options["read-only"] = "yes"
            else:
                options["read-only"] = "no"
            options["frontend-dev"] = frontend_dev
            devtype = disk.get("device")
            if devtype != "disk":
                options["devtype"] = devtype

            yield BlockDevice(Port(backend_domain, port_id, "block")), options

    @staticmethod
    def find_unused_frontend(vm, devtype="disk"):
        """
        Find unused block frontend device node for <target dev=.../> parameter
        """
        assert vm.is_running()

        xml = vm.libvirt_domain.XMLDesc()
        parsed_xml = lxml.etree.fromstring(xml)
        used = [
            target.get("dev", None)
            for target in parsed_xml.xpath("//domain/devices/disk/target")
        ]
        if devtype == "cdrom" and "xvdd" not in used:
            # prefer 'xvdd' for CDROM if available; only first 4 disks are
            # emulated in HVM, which means only those are bootable
            return "xvdd"
        for dev in Storage.AVAILABLE_FRONTENDS:
            if dev not in used:
                return dev
        return None

    @qubes.ext.handler("device-pre-attach:block")
    def on_device_pre_attached_block(self, vm, event, device, options):
        # pylint: disable=unused-argument
        self.pre_attachment_internal(vm, device, options)

        vm.libvirt_domain.attachDevice(
            vm.app.env.get_template("libvirt/devices/block.xml").render(
                device=device, vm=vm, options=options
            )
        )

    def refuse_unavailable(
        self,
        device,
        attachments,
        frontends,
        force,
        check_local_usage=True,
    ):
        """
        Refuse to hand out a device that is not available for reasons other than
        being attached: a subdevice is attached, use inside the backend qube,
        or a backend does not report usage at all.

        `check_local_usage=False` ignores the last one for backward
        compatibility.
        """
        if not frontends:
            sub_attach = attachments.attached_subdevice(device)
            if sub_attach is not None:
                subdevice, _frontends = sub_attach
                raise qubes.exc.DeviceUsed(
                    f"Device {device} cannot be attached: its subdevice "
                    f"{subdevice} is attached to another VM."
                )
            parent_attach = attachments.attached_ancestor(device)
            if parent_attach is not None:
                parent, _frontends = parent_attach
                raise qubes.exc.DeviceUsed(
                    f"Device {device} cannot be attached: its parent "
                    f"{parent} is attached to another VM."
                )

            # Guardian for local usage, DeviceAlreadyAttached is checked below.
            if device.busy:
                if not force:
                    raise qubes.exc.DeviceUsed(
                        f"Device {device} is busy: it or one of its children "
                        "is used by backend VM."
                    )
                device.backend_domain.log.warning(
                    "%s is busy, force-attaching anyway",
                    device,
                )

        if (
            check_local_usage
            and not force
            and not device.backend_domain.devices["block"].usage_tracking
        ):
            # The backend does not report local device usage.
            subdevices = device.subdevices
            if subdevices:
                names = ", ".join(str(sub) for sub in subdevices)
                raise qubes.exc.DeviceUsed(
                    f"VM {device.backend_domain.name} doesn't have sufficiently"
                    f" up-to-date version of qubes-utils. {device} contains "
                    f"subdevices ({names}) and attaching may corrupt its "
                    f"filesystem. Repeat with --force to attach regardless."
                )

    @staticmethod
    def refuse_already_attached(vm, device, frontends):
        """
        Refuse to hand out a device another qube is holding right now.
        """
        if not frontends:
            return

        if vm in frontends:
            raise qubes.exc.DeviceAlreadyAttached(
                f"Device {device} is already attached to this VM ({vm})."
            )

        raise qubes.exc.DeviceAlreadyAttached(
            f"Device {device} is already attached to another VM."
        )

    @qubes.ext.handler("device-check-available:block")
    def on_device_check_available_block(self, vm, event, device, options):
        """
        Checks if device can be attached.

        Used in `QubesVM.start()` while nothing has been allocated yet,
        so raising here aborts the start. Prevents forcible stealing of
        a device from another qube.
        """
        # pylint: disable=unused-argument
        if isinstance(device, qubes.device_protocol.UnknownDevice):
            return

        attachments = device.backend_domain.devices.attachments()
        frontends = attachments.frontends(device.port)

        # With `check_local_usage=False`, even if the backend VM does not have a
        # device watcher, the block device will be taken and attached, which may
        # disrupt local usage.
        self.refuse_unavailable(
            device,
            attachments,
            frontends,
            force=False,
            check_local_usage=False,
        )
        self.refuse_already_attached(vm, device, frontends)

    def pre_attachment_internal(self, vm, device, options):
        if isinstance(device, qubes.device_protocol.UnknownDevice):
            print(
                f"{str(device.devclass).capitalize()} device {device} "
                "not available, skipping.",
                file=sys.stderr,
            )
            raise qubes.exc.UnrecognizedDevice()

        # Consumed here, it is not a property of the attachment.
        force = qubes.property.bool(None, None, options.pop("force", "no"))

        attachments = device.backend_domain.devices.attachments()
        frontends = attachments.frontends(device.port)

        self.refuse_unavailable(device, attachments, frontends, force)

        # validate options
        for option, value in options.items():
            if option == "frontend-dev":
                if not value.startswith("xvd") and not value.startswith("sd"):
                    raise qubes.exc.QubesValueError(
                        "Invalid frontend-dev option value: " + value
                    )
            elif option == "read-only":
                options[option] = (
                    "yes" if qubes.property.bool(None, None, value) else "no"
                )
            elif option == "devtype":
                if value not in ("disk", "cdrom"):
                    raise qubes.exc.QubesValueError(
                        "devtype option can only have "
                        "'disk' or 'cdrom' value"
                    )
            else:
                raise qubes.exc.QubesValueError(
                    "Unsupported option {}".format(option)
                )

        if "read-only" not in options:
            options["read-only"] = "yes" if device.mode == "r" else "no"
        if options.get("read-only", "no") == "no" and device.mode == "r":
            raise qubes.exc.QubesValueError(
                "This device can be attached only read-only"
            )

        if not vm.is_running():
            print(
                f"Can not attach device, qube {vm.name} is not running.",
                file=sys.stderr,
            )
            return

        if not isinstance(device, BlockDevice):
            print(
                "The device is not recognized as block device, "
                f"skipping attachment of {device}",
                file=sys.stderr,
            )
            return

        self.refuse_already_attached(vm, device, frontends)

        if not device.backend_domain.is_running():
            raise qubes.exc.QubesVMNotRunningError(
                device.backend_domain,
                f"Domain {device.backend_domain.name} needs to be running "
                f"to attach device from it",
            )

        self.devices_cache[device.backend_domain.name][device.port_id] = vm

        if "frontend-dev" not in options:
            options["frontend-dev"] = self.find_unused_frontend(
                vm, options.get("devtype", "disk")
            )

        asyncio.ensure_future(self._refresh_device_list(device))

    async def _refresh_device_list(self, device):
        """
        Ask the backend VM to refresh which devices it exports, by
        re-triggering udev change events for this device's subtree.
        """
        backend = device.backend_domain
        if not backend.is_running():
            return
        name = device.port_id.replace("_", "/")
        try:
            await backend.run_service_for_stdio(
                "qubes.RefreshBlockDevices",
                user="root",
                input=name.encode() + b"\n",
            )
        except Exception:  # pylint: disable=broad-except
            backend.log.warning(
                "failed to refresh block device list for %s", device.port_id
            )

    @qubes.ext.handler("domain-start")
    async def on_domain_start(self, vm, _event, **_kwargs):
        # pylint: disable=unused-argument
        to_attach = {}
        assignments = vm.devices["block"].get_assigned_devices()
        # the most specific assignments first
        for assignment in reversed(sorted(assignments)):
            if assignment.required:
                # already attached
                continue
            for device in assignment.devices:
                if isinstance(device, qubes.device_protocol.UnknownDevice):
                    continue
                if device.busy:
                    continue
                if device.attachment:
                    continue
                if not assignment.matches(device):
                    print(
                        "Unrecognized identity, skipping attachment of device "
                        f"from the port {assignment}",
                        file=sys.stderr,
                    )
                    continue
                # chose first assignment (the most specific) and ignore rest
                if device not in to_attach:
                    # make it unique
                    to_attach[device] = assignment.clone(device=device)
        in_progress = set()
        for assignment in to_attach.values():
            in_progress.add(
                asyncio.ensure_future(self.attach_and_notify(vm, assignment))
            )
        if in_progress:
            await asyncio.wait(in_progress)

    async def attach_and_notify(self, vm, assignment):
        # bypass DeviceCollection logic preventing double attach
        device = assignment.device
        if assignment.mode.value == "ask-to-attach":
            allowed = await utils.confirm_device_attachment(
                device, {vm: assignment}
            )
            allowed = allowed.strip()
            if vm.name != allowed:
                return
        try:
            self.on_device_pre_attached_block(
                vm, "device-pre-attach:block", device, assignment.options
            )
        except qubes.exc.QubesException as e:
            # Do not interrupt attachments of other devices if this one fails.
            log = vm.log.error if assignment.required else vm.log.warning
            log("not attaching %s: %s", device, e)
            return
        await vm.fire_event_async(
            "device-attach:block", device=device, options=assignment.options
        )

    @qubes.ext.handler("domain-shutdown")
    async def on_domain_shutdown(self, vm, event, **_kwargs):
        """
        Remove from cache devices attached to or exposed by the vm.
        """
        # pylint: disable=unused-argument

        # devices exposed by the shutting-down backend vm:
        # notify that they are gone and detach them from frontend vms
        for dev_id, front_vm in self.devices_cache[vm.name].items():
            dev = BlockDevice(Port(vm, dev_id, "block"))
            vm.fire_event("device-removed:block", port=dev.port)
            if front_vm is not None:
                await self.detach_and_notify(front_vm, dev.port)
        self.devices_cache[vm.name] = {}

        # devices attached to shutting-down frontend vm: notify detach
        utils.detach_attached_devices_on_shutdown(self, vm, BlockDevice)

    def ensure_detach(self, vm, port):
        """
        Run this method if device is no longer detected.

        If usb device which exposes block device is removed a zombie block
         device may remain in vm xml, so we ensure that it will be removed too.
        """
        self.on_device_pre_detached_block(vm, "device-pre-detach:block", port)

    async def detach_and_notify(self, vm, port):
        # bypass DeviceCollection logic preventing double attach
        self.on_device_pre_detached_block(vm, "device-pre-detach:block", port)
        await vm.fire_event_async("device-detach:block", port=port)

    @qubes.ext.handler("qubes-close", system=True)
    def on_qubes_close(self, app, event):
        # pylint: disable=unused-argument
        self.devices_cache.clear()

    @qubes.ext.handler("device-pre-detach:block")
    def on_device_pre_detached_block(self, vm, event, port):
        # pylint: disable=unused-argument
        if not vm.is_running():
            return

        # need to enumerate attached devices to find frontend_dev option (at
        # least)
        for attached_device, options in self.on_device_list_attached(vm, event):
            if attached_device.port == port:
                self.devices_cache[port.backend_domain.name][
                    port.port_id
                ] = None
                vm.libvirt_domain.detachDevice(
                    vm.app.env.get_template("libvirt/devices/block.xml").render(
                        device=attached_device, vm=vm, options=options
                    )
                )
                break
