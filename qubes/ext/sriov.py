#
# The Qubes OS Project, https://www.qubes-os.org/
#
# Copyright (C) 2026  Laszlo Zrubecz <mail@zrubi.hu>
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

"""Pool of SR-IOV virtual functions for disposables.

A disposable template with the ``sriov-pool`` feature set to a
``<vendor>:<device>`` selector, for example ``8086:7d55``, gives every new
disposable one free SR-IOV virtual function (VF) matching the selector. The VF
is assigned to the disposable as ``required``. It becomes free again when the
disposable is removed.

Only disposables which are removed automatically (``auto_cleanup``), such as
the ones started from the menu or by :program:`qvm-run`, get a virtual
function. Named disposables are not changed.

Creating the VFs is not part of this extension, it depends on the hardware
and its driver.
"""

import itertools
import os
import re

import qubes.device_protocol
import qubes.exc
import qubes.ext
import qubes.utils
import qubes.vm.dispvm

FEATURE = "sriov-pool"

_SELECTOR = re.compile(r"\A([0-9a-f]{4}):([0-9a-f]{4})\Z", re.IGNORECASE)


def parse_selector(value):
    """Split a ``<vendor>:<device>`` selector.

    :param str value: value of the ``sriov-pool`` feature
    :return: vendor and device ID, lower case, without the ``0x`` prefix
    :rtype: tuple[str, str]
    :raises qubes.exc.QubesValueError: when the value is not a selector
    """
    match = _SELECTOR.match(value)
    if not match:
        raise qubes.exc.QubesValueError(
            "Invalid {} value {!r}, expected <vendor>:<device> in "
            "hexadecimal, for example 8086:7d55".format(FEATURE, value)
        )
    return match.group(1).lower(), match.group(2).lower()


def _read_id(path):
    """Read a PCI vendor or device ID from sysfs, for example ``0x8086``."""
    try:
        with open(path, encoding="ascii") as sysfs_file:
            value = sysfs_file.read().strip().lower()
    except (OSError, UnicodeDecodeError):
        return None
    return value[2:] if value.startswith("0x") else value


def find_virtual_functions(vendor, device):
    """List the virtual functions of the given type present in the host.

    Only devices which have a ``physfn`` link in sysfs are virtual functions.

    :param str vendor: vendor ID, lower case hexadecimal
    :param str device: device ID, lower case hexadecimal
    :return: port IDs of the matching devices, sorted by PCI address
    :rtype: list[str]
    """
    base = os.path.join(qubes.utils.SYSFS_BASE, "bus", "pci", "devices")
    try:
        sbdfs = sorted(os.listdir(base))
    except OSError:
        return []

    result = []
    for sbdf in sbdfs:
        path = os.path.join(base, sbdf)
        if not os.path.lexists(os.path.join(path, "physfn")):
            continue
        if _read_id(os.path.join(path, "vendor")) != vendor:
            continue
        if _read_id(os.path.join(path, "device")) != device:
            continue
        try:
            port_id = qubes.utils.sbdf_to_path(sbdf)
        except (OSError, ValueError):
            # unusual device, or it went away while reading sysfs
            continue
        if port_id is not None:
            result.append(port_id)
    return result


def _holds(assignment, backend, port_id, vendor, device):
    """Check if the assignment holds the device on the given port."""
    if assignment.backend_domain != backend:
        return False
    if assignment.port_id == port_id:
        return True
    if assignment.port_id != "*":
        return False
    # Assigned by device ID, any port: it may hold this device too.
    ids = [part.lower() for part in assignment.device_id.split(":")[:2]]
    ids = [part[2:] if part.startswith("0x") else part for part in ids]
    return ids == [vendor, device]


def is_in_use(app, port_id, vendor, device):
    """Check if any qube has the device assigned or attached.

    Assignments of halted qubes count too.

    :param qubes.Qubes app: the application
    :param str port_id: port ID of the device in dom0
    :param str vendor: vendor ID of the device
    :param str device: device ID of the device
    :rtype: bool
    """
    backend = app.domains[0]
    for qube in app.domains:
        if qube == backend:
            continue
        pci = qube.devices["pci"]
        for assignment in itertools.chain(
            pci.get_assigned_devices(), pci.get_attached_devices()
        ):
            if _holds(assignment, backend, port_id, vendor, device):
                return True
    return False


def pick_free_virtual_function(vm, vendor, device):
    """Find a virtual function which no qube has.

    :param vm: the disposable, used for the application and for logging
    :param str vendor: vendor ID, lower case hexadecimal
    :param str device: device ID, lower case hexadecimal
    :return: the first free device, or None
    :rtype: qubes.device_protocol.DeviceInfo | None
    """
    backend = vm.app.domains[0]
    for port_id in find_virtual_functions(vendor, device):
        if is_in_use(vm.app, port_id, vendor, device):
            continue
        dev = backend.devices["pci"][port_id]
        if isinstance(dev, qubes.device_protocol.UnknownDevice):
            vm.log.warning(
                "Skipping %s: no information about the device", port_id
            )
            continue
        return dev
    return None


class SRIOVPoolExtension(qubes.ext.Extension):
    """Assign a free SR-IOV virtual function to new disposables."""

    @qubes.ext.handler("domain-create-on-disk", vm=qubes.vm.dispvm.DispVM)
    async def on_domain_create_on_disk(self, vm, event, **kwargs):
        """Assign a virtual function to a new disposable, if its template has
        the ``sriov-pool`` feature.

        If that fails, the disposable is removed before the exception is
        passed on, because the code which creates a disposable does not clean
        up after a failure of this event.

        :raises qubes.exc.QubesException: when there is no free virtual
            function, or the feature value is invalid
        """
        # pylint: disable=unused-argument
        if not vm.auto_cleanup:
            # named disposable: not removed automatically, so its virtual
            # function would not return to the pool
            return
        selector = vm.template.features.get(FEATURE, None)
        if not selector:
            return

        try:
            vendor, device = parse_selector(selector)

            # There must be no await between choosing the device and assign()
            # adding the assignment. Then disposables which are created at
            # the same time cannot get the same device.
            dev = pick_free_virtual_function(vm, vendor, device)
            if dev is None:
                raise qubes.exc.QubesException(
                    "No free SR-IOV virtual function {}:{} for a disposable "
                    "based on {}".format(vendor, device, vm.template.name)
                )
            vm.log.info("Assigning SR-IOV virtual function %s", dev.port_id)
            await vm.devices["pci"].assign(
                qubes.device_protocol.DeviceAssignment(dev, mode="required")
            )
        except:
            try:
                await vm.cleanup()
            except Exception:  # pylint: disable=broad-except
                vm.log.exception(
                    "failed to clean up after failed SR-IOV assignment"
                )
            raise
