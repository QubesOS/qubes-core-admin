# pylint: disable=too-many-lines
#
# The Qubes OS Project, https://www.qubes-os.org/
#
# Copyright (C) 2010-2015  Joanna Rutkowska <joanna@invisiblethingslab.com>
# Copyright (C) 2013-2015  Marek Marczykowski-Górecki
#                              <marmarek@invisiblethingslab.com>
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

import asyncio
import base64
import grp
import pathlib
import re
import os
import os.path
import shutil
import string
import subprocess

from contextlib import asynccontextmanager
from typing import Awaitable, Any, Literal

import libvirt  # pylint: disable=import-error
import lxml.etree

import qubes
import qubes.config
import qubes.exc
import qubes.storage
import qubes.utils
import qubes.vm
import qubes.vm.adminvm
import qubes.vm.mix.net
from qubes.device_protocol import DeviceInterface, DeviceCategory

qmemman_present = False
try:
    import qubes.qmemman.client  # pylint: disable=wrong-import-position

    qmemman_present = True
except ImportError:
    pass

# overhead of per-qube/per-vcpu Xen structures,
# taken from OpenStack nova/virt/xenapi/driver.py
# see https://wiki.openstack.org/wiki/XenServer/Overhead
# add an extra MB because Nova rounds up to MBs
MEM_OVERHEAD_BASE = (3 + 1) * 1024 * 1024
MEM_OVERHEAD_PER_VCPU = 3 * 1024 * 1024 / 2

_vm_uuid_re = re.compile(rb"\A/vm/[0-9a-f]{8}(?:-[0-9a-f]{4}){4}[0-9a-f]{8}\Z")


def _setter_kernel(self, prop, value):
    """
    Helper for setting the domain kernel and running sanity checks on it.
    """
    # pylint: disable=unused-argument
    if not value:
        return ""
    value = str(value)
    if "/" in value:
        raise qubes.exc.QubesPropertyValueError(
            self, prop, value, "Kernel name cannot contain '/'"
        )
    return value


def _setter_kernelopts(self, prop, value):
    """
    Helper for setting the domain kernelopts and running sanity checks on it.
    """
    if not value:
        return ""
    value = str(value)
    # At least some parts of the Xen boot ABI limits the cmdline to 1024 chars.
    # Limit it here to 512 chars, to leave some space for kernelopts_common
    # and still be safe also against off-by-one errors.
    if len(value) > 512:
        raise qubes.exc.QubesPropertyValueError(
            self, prop, value, "Kernelopts value too long (512 chars max)"
        )
    return value


def setter_allowed_reboots(self, prop, value):
    value = int(value)
    if value < -1:
        raise qubes.exc.QubesPropertyValueError(
            self, prop, value, "{!s} must be above -1:".format(prop)
        )
    return value


def _setter_positive_int(self, prop, value):
    """Helper for setting a positive int. Checks that the int is > 0"""
    # pylint: disable=unused-argument
    value = int(value)
    if value <= 0:
        raise qubes.exc.QubesPropertyValueError(
            self, prop, value, "{!s} must be positive".format(prop)
        )
    return value


def _setter_non_negative_int(self, prop, value):
    """Helper for setting a positive int. Checks that the int is >= 0"""
    # pylint: disable=unused-argument
    value = int(value)
    if value < 0:
        raise qubes.exc.QubesPropertyValueError(
            self, prop, value, "{!s} must be positive or zero".format(prop)
        )
    return value


def _setter_default_user(self, prop, value):
    """Helper for setting default user"""
    value = str(value)
    # specifically forbid: ':', ' ', """, '"'
    allowed_chars = string.ascii_letters + string.digits + "_-+,."
    if not all(c in allowed_chars for c in value):
        raise qubes.exc.QubesPropertyValueError(
            self,
            prop,
            value,
            "Username can contain only those characters: " + allowed_chars,
        )
    return value


def _setter_denied_list(self, prop, value):
    """Helper for setting denied list"""
    # Although the property has type str, loading an empty value from XML leads
    # to None.
    if not value:
        return ""

    value = str(value)
    # remove duplicates
    value = "".join(
        sorted(map(repr, set(DeviceInterface.from_str_bulk(value))))
    )

    # The requirements for the interface encoding are more relaxed
    #   in the DeviceInterface class compared to the denied list.
    # allowed classes: block, usb, mic, pci, *
    # allowed interface encoding: hex digits + *
    pattern = r"^([bump\*][0123456789abcdef\*]{6})*$"
    if not re.fullmatch(pattern, value):
        raise qubes.exc.QubesPropertyValueError(
            self,
            prop,
            value,
            "Interface code list should be in the form chhhhhhchhhhhh...,"
            'where c is one of "b", "u", "m", "p", "*" '
            'and h is a hexdigit or "*".',
        )
    return value


def _setter_virt_mode(self, prop, value):
    value = str(value)
    value = value.lower()
    if value not in ("hvm", "pv", "pvh"):
        raise qubes.exc.QubesPropertyValueError(
            self,
            prop,
            value,
            "Invalid virtualization mode, supported values: hvm, pv, pvh",
        )
    if value == "pvh" and list(self.devices["pci"].get_assigned_devices()):
        raise qubes.exc.QubesPropertyValueError(
            self,
            prop,
            value,
            "pvh mode can't be set if pci devices are assigned",
        )
    return value


def _setter_kbd_layout(self, prop, value):
    if not value.isascii():
        raise qubes.exc.QubesPropertyValueError(
            self, prop, value, "Keyboard layouts must be ASCII"
        )
    untrusted_xkb_layout = value.split("+")
    if len(untrusted_xkb_layout) != 3:
        raise qubes.exc.QubesPropertyValueError(
            self, prop, value, "invalid number of keyboard layout parameters"
        )

    untrusted_layout = untrusted_xkb_layout[0]
    untrusted_variant = untrusted_xkb_layout[1]
    untrusted_options = untrusted_xkb_layout[2]

    re_variant = r"\A[a-zA-Z0-9-_]*\Z"
    re_options = r"\A[a-zA-Z0-9-_:,]*\Z"

    if not untrusted_layout.isalpha():
        raise qubes.exc.QubesPropertyValueError(
            self, prop, value, "Invalid keyboard layout provided"
        )
    if not re.match(re_variant, untrusted_variant):
        raise qubes.exc.QubesPropertyValueError(
            self, prop, value, "Invalid layout variant provided"
        )
    if not re.match(re_options, untrusted_options):
        raise qubes.exc.QubesPropertyValueError(
            self, prop, value, "Invalid layout options provided"
        )

    return value


def _default_bootmode(self):
    """
    Return the VM's default bootmode. If that doesn't exist, return the
    template's default bootmode for AppVMs, and if that doesn't exist return
    the special value "default".
    """
    if "boot-mode.active" in self.features:
        bootmode_value = self.features["boot-mode.active"]
        if bootmode_value == "default":
            return "default"
        kernelopts = self.features.check_with_template(
            f"boot-mode.kernelopts.{bootmode_value}", None
        )
        if kernelopts is not None:
            return bootmode_value
    subject = self
    while hasattr(subject, "template"):
        if hasattr(subject.template, "appvm_default_bootmode"):
            bootmode_value = subject.template.appvm_default_bootmode
            if bootmode_value == "default":
                return "default"
            kernelopts = subject.features.check_with_template(
                f"boot-mode.kernelopts.{bootmode_value}", None
            )
            if kernelopts is not None:
                return bootmode_value
        subject = subject.template
    return "default"


def _default_virt_mode(self):
    if list(self.devices["pci"].get_assigned_devices()):
        return "hvm"
    try:
        template = get_active_template(self)
        return template.virt_mode
    except AttributeError:
        return "pvh"


def default_with_template(prop, default, active):
    """Return a callable for 'default' argument of a property. Use a value
    from a template (if any), otherwise *default*

    If *active*, query *active_template* first, else go straight to *template*.
    """

    def _func(self):
        try:
            if active:
                return getattr(get_active_template(self), prop)
            return getattr(self.template, prop)
        except AttributeError:
            if callable(default):
                return default(self)
            return default

    return _func


def _default_maxmem(self):
    # first check for any reason to _not_ enable qmemman
    if not self.is_memory_balancing_possible():
        return 0

    # Linux specific cap: max memory can't scale beyond 10.79*init_mem
    # see https://groups.google.com/forum/#!topic/qubes-devel/VRqkFj1IOtA
    if self.features.get("os", None) == "Linux":
        default_maxmem = self.memory * 10
    else:
        default_maxmem = 4000

    # don't use default larger than half of physical ram
    default_maxmem = min(
        default_maxmem, int(self.app.host.memory_total / 1024 / 2)
    )

    return default_with_template("maxmem", default_maxmem, active=True)(self)


def _default_kernelopts(self):
    """
    Return default kernel options for the given kernel. If kernel directory
    contains 'default-kernelopts-{pci,nopci}.txt' file, use that. Otherwise,
    use built-in defaults.
    For qubes without PCI devices, kernelopts of qube's template are
    considered (for template-based qubes).
    """
    if not self.kernel:
        return ""
    if "kernel" in self.volumes:
        kernels_dir = self.storage.kernels_dir
    else:
        kernels_dir = os.path.join(
            qubes.config.system_path["qubes_kernels_base_dir"], self.kernel
        )
    any_pci_assigned = bool(list(self.devices["pci"].get_assigned_devices()))
    extra_opts = ""
    if any_pci_assigned:
        path = os.path.join(kernels_dir, "default-kernelopts-pci.txt")
        if self.app.domains[0].features.get("suspend-s0ix", False):
            extra_opts = " qubes_exp_pm_use_suspend=1"
    else:
        try:
            return self.template.kernelopts
        except AttributeError:
            pass
        path = os.path.join(kernels_dir, "default-kernelopts-nopci.txt")
    if os.path.exists(path):
        with open(path, encoding="ascii") as f_kernelopts:
            return f_kernelopts.read().strip() + extra_opts
    else:
        return (
            qubes.config.defaults["kernelopts_pcidevs"]
            if any_pci_assigned
            else qubes.config.defaults["kernelopts"]
        ) + extra_opts


QmemmanComands = Literal[
    "request_mem",
    "set_mem",
    "save_mem",
    "claim_mem",
    "close",
]

LibvirtEvents = Literal[
    "DEFINED",
    "UNDEFINED",
    "STARTED",
    "SUSPENDED",
    "RESUMED",
    "STOPPED",
    "SHUTDOWN",
    "PMSUSPENDED",
    "CRASHED",
]


def _get_libvirt_event_dict() -> dict[int, dict[str, Any]]:
    libvirt_event_dict = {
        0: {"event": "DEFINED", "pretty": "Defined", "details": {}},
        1: {"event": "UNDEFINED", "pretty": "Undefined", "details": {}},
        2: {"event": "STARTED", "pretty": "Started", "details": {}},
        3: {"event": "SUSPENDED", "pretty": "Paused", "details": {}},
        4: {"event": "RESUMED", "pretty": "Resumed", "details": {}},
        5: {"event": "STOPPED", "pretty": "Halted", "details": {}},
        6: {"event": "SHUTDOWN", "pretty": "Halting", "details": {}},
        7: {"event": "PMSUSPENDED", "pretty": "Suspended", "details": {}},
        8: {"event": "CRASHED", "pretty": "Crashed", "details": {}},
    }
    libvirt_names = dir(libvirt)
    event_prefix = "VIR_DOMAIN_EVENT_"
    for event_number, event_dict in libvirt_event_dict.items():
        curr_event = event_prefix + str(event_dict["event"])
        assert event_number == getattr(libvirt, curr_event)
        curr_event_prefix = curr_event + "_"
        for name in libvirt_names:
            if not name.startswith(curr_event_prefix):
                continue
            detail_id = int(getattr(libvirt, name))
            detail_pretty = str(
                name[len(curr_event_prefix) :].capitalize().replace("_", " ")
            )
            assert isinstance(event_dict["details"], dict)
            event_dict["details"][detail_id] = detail_pretty
    return libvirt_event_dict


def get_active_template(self):
    return getattr(self, "active_template", getattr(self, "template", None))


class QubesVM(qubes.vm.mix.net.NetVMMixin, qubes.vm.LocalVM):
    """Base functionality of Qubes VM shared between all VMs.

    The following events are raised on this class or its subclasses:

        .. event:: domain-init (subject, event)

            Fired at the end of class' constructor.

            :param subject: Event emitter (the qube object)
            :param event: Event name (``'domain-init'``)

        .. event:: domain-load (subject, event)

            Fired after the qube was loaded from :file:`qubes.xml`

            :param subject: Event emitter (the qube object)
            :param event: Event name (``'domain-load'``)

        .. event:: domain-pre-start \
                (subject, event, start_guid, mem_required)

            Fired at the beginning of :py:meth:`start` method.

            Handler for this event may be asynchronous.

            :param subject: Event emitter (the qube object)
            :param event: Event name (``'domain-pre-start'``)

            *other arguments are as in :py:meth:`start`*

        .. event:: domain-pre-spawn (subject, event, start_guid)

            Fired just before creating libvirt domain.
            But after preparation steps - verifying storage, requesting memory,
            starting netvm etc.

            :param subject: Event emitter (the qube object)
            :param event: Event name (``'domain-pre-spawn'``)

            Handler for this event may be asynchronous.

            *other arguments are as in :py:meth:`start`*

        .. event:: domain-spawn (subject, event, start_guid)

            Fired after creating libvirt domain.

            :param subject: Event emitter (the qube object)
            :param event: Event name (``'domain-spawn'``)

            Handler for this event may be asynchronous.

            *other arguments are as in :py:meth:`start`*

        .. event:: domain-start (subject, event, start_guid)

            Fired at the end of :py:meth:`start` method.

            Handler for this event may be asynchronous.

            :param subject: Event emitter (the qube object)
            :param event: Event name (``'domain-start'``)

            *other arguments are as in :py:meth:`start`*

        .. event:: domain-start-failed (subject, event, reason)

            Fired when :py:meth:`start` method fails.
            or if domain has a `prohibit-start` feature.
            *reason* argument is a textual error message.

            Handler for this event may be asynchronous.

            :param subject: Event emitter (the qube object)
            :param event: Event name (``'domain-start-failed'``)

        .. event:: domain-pre-paused (subject, event)

            Fired at the beginning of :py:meth:`pause` method and before
            ``libvirt_domain.suspend()``.

            Handler for this event may be asynchronous.

            :param subject: Event emitter (the qube object)
            :param event: Event name (``'domain-pre-paused'``)

        .. event:: domain-paused (subject, event)

            Fired when the domain has been paused.

            Handler for this event may be asynchronous.

            :param subject: Event emitter (the qube object)
            :param event: Event name (``'domain-paused'``)

        .. event:: domain-pre-unpaused (subject, event)

            Fired at the beginning of :py:meth:`unpause` method and before
            ``libvirt_domain.resume()``.

            Handler for this event may be asynchronous.

            :param subject: Event emitter (the qube object)
            :param event: Event name (``'domain-pre-unpaused'``)

        .. event:: domain-unpaused (subject, event)

            Fired when the domain has been unpaused.

            Handler for this event may be asynchronous.

            :param subject: Event emitter (the qube object)
            :param event: Event name (``'domain-unpaused'``)

        .. event:: domain-suspended (subject, event)

            Fired when the domain has been suspended.

            Handler for this event may be asynchronous.

            :param subject: Event emitter (the qube object)
            :param event: Event name (``'domain-suspended'``)

        .. event:: domain-resumed (subject, event)

            Fired when the domain has been resumed from suspend.

            Handler for this event may be asynchronous.

            :param subject: Event emitter (the qube object)
            :param event: Event name (``'domain-resumed'``)

        .. event:: domain-stopped (subject, event)

            Fired when domain has been stopped.

            This event is emitted before ``'domain-shutdown'`` and will trigger
            the cleanup in QubesVM. So if you require that the cleanup has
            already run use ``'domain-shutdown'``.

            Note that you can receive this event as soon as you received
            ``'domain-pre-start'``. This also can be emitted in case of a
            startup failure, before or after ``'domain-start-failed'``.

            Handler for this event may be asynchronous.

            :param subject: Event emitter (the qube object)
            :param event: Event name (``'domain-stopped'``)

        .. event:: domain-shutdown (subject, event)

            Fired when domain has been shut down. It is generated after
            ``'domain-stopped'``.

            Note that you can receive this event as soon as you received
            ``'domain-pre-start'``. This also can be emitted in case of a
            startup failure, before or after ``'domain-start-failed'``.

            Handler for this event may be asynchronous.

            :param subject: Event emitter (the qube object)
            :param event: Event name (``'domain-shutdown'``)

        .. event:: domain-pre-shutdown (subject, event, force)

            Fired at the beginning of :py:meth:`shutdown` method.

            Handler for this event may be asynchronous.

            :param subject: Event emitter (the qube object)
            :param event: Event name (``'domain-pre-shutdown'``)
            :param force: If the shutdown is to be forceful

        .. event:: domain-shutdown-failed (subject, event, reason)

            Fired when ``domain-pre-shutdown`` event was sent, but the actual
            shutdown operation failed. It can be caused by other
            ``domain-pre-shutdown`` handler blocking the operation with an
            exception, or a shutdown timeout.

            Handler for this event may be asynchronous.

            :param subject: Event emitter (the qube object)
            :param event: Event name (``'domain-shutdown-failed'``)
            :param reason: Error message

        .. event:: domain-cmd-pre-run (subject, event, start_guid)

            Fired at the beginning of :py:meth:`run_service` method.

            Handler for this event may be asynchronous.

            :param subject: Event emitter (the qube object)
            :param event: Event name (``'domain-cmd-pre-run'``)
            :param start_guid: If the gui daemon can be started

        .. event:: domain-create-on-disk (subject, event)

            Fired at the end of :py:meth:`create_on_disk` method.

            Handler for this event may be asynchronous.

            :param subject: Event emitter (the qube object)
            :param event: Event name (``'domain-create-on-disk'``)

        .. event:: domain-remove-from-disk (subject, event)

            Fired at the beginning of :py:meth:`remove_from_disk` method, before
            the qube directory is removed.

            Handler for this event may be asynchronous.

            :param subject: Event emitter (the qube object)
            :param event: Event name (``'domain-remove-from-disk'``)

        .. event:: domain-clone-files (subject, event, src)

            Fired at the end of :py:meth:`clone_disk_files` method.

            Handler for this event may be asynchronous.

            :param subject: Event emitter (the qube object)
            :param event: Event name (``'domain-clone-files'``)
            :param src: source qube

        .. event:: domain-verify-files (subject, event)

            Fired at the end of :py:meth:`clone_disk_files` method.

            :param subject: Event emitter (the qube object)
            :param event: Event name (``'domain-verify-files'``)

            If you think some files are missing or damaged, raise an exception.

        .. event:: domain-is-fully-usable (subject, event)

            Fired at the end of :py:meth:`clone_disk_files` method.

            :param subject: Event emitter (the qube object)
            :param event: Event name (``'domain-is-fully-usable'``)

            You may ``yield False`` from the handler if you think the qube is
            not fully usable. This will cause the domain to be in "transient"
            state in the domain lifecycle.

        .. event:: domain-qdb-create (subject, event)

            Fired at the end of :py:meth:`create_qdb_entries` method.

            :param subject: Event emitter (the qube object)
            :param event: Event name (``'domain-qdb-create'``)

            This event is a good place to add your custom entries to the qdb.

        .. event:: domain-qdb-change:watched-path (subject, event, path)

            Fired when watched QubesDB entry is changed. See
            :py:meth:`watch_qdb_path`. *watched-path* part of event name is
            what path was registered for watching, *path* in event argument
            is what actually have changed (which may be different if watching a
            directory, i.e. a path with `/` at the end).

            :param subject: Event emitter (the qube object)
            :param event: Event name (``'domain-qdb-change'``)
            :param path: changed QubesDB path

        .. event:: backup-get-files (subject, event)

            Collects additional file to be included in a backup.

            :param subject: Event emitter (the qube object)
            :param event: Event name (``'backup-get-files'``)

            Handlers should yield paths of the files.

        .. event:: domain-restore (subject, event)

            Domain was just restored from backup, although the storage was not
            yet verified and the app object was not yet saved.

            :param subject: Event emitter (the qube object)
            :param event: Event name (``'domain-restore'``)

        .. event:: domain-feature-pre-set:feature (subject, event, feature,
            value [, oldvalue])

            A feature will be changed. This event is fired before value is set.
            If any handler raises an exception, value will not be set.
            *oldvalue* is present only when there was any.

            :param subject: Event emitter (the qube object)
            :param event: Event name (``'domain-feature-pre-set:' feature``)
            :param feature: feature name
            :param value: new value
            :param oldvalue: old value, if any

        .. event:: domain-feature-set:feature (subject, event, feature, value
            [, oldvalue])

            A feature was changed. This event is fired before bare
            `domain-feature-set` event.
            *oldvalue* is present only when there was any.

            :param subject: Event emitter (the qube object)
            :param event: Event name (``'domain-feature-set:' feature``)
            :param feature: feature name
            :param value: new value
            :param oldvalue: old value, if any

        .. event:: domain-feature-delete:feature (subject, event, feature)

            A feature was removed. This event is fired before bare
            `domain-feature-delete` event.

            :param subject: Event emitter (the qube object)
            :param event: Event name (``'domain-feature-delete:' feature``)
            :param feature: feature name

        .. event:: domain-feature-pre-delete:feature (subject, event, feature)

            A feature will be removed. This event is fired before feature is
            removed. If any handler raises an exception,feature will not be
            removed.

            :param subject: Event emitter (the qube object)
            :param event: Event name (``'domain-feature-pre-delete:' feature``)
            :param feature: feature name

        .. event:: domain-tag-add:tag (subject, event, tag)

            A tag was added.

            :param subject: Event emitter (the qube object)
            :param event: Event name (``'domain-tag-add:' tag``)
            :param tag: tag name

        .. event:: domain-tag-delete:tag (subject, event, tag)

            A feature was removed.

            :param subject: Event emitter (the qube object)
            :param event: Event name (``'domain-tag-delete:' tag``)
            :param tag: tag name

        .. event:: domain-import-volume (subject, event, name, source)

            A volume has been imported.

            :param subject: Event emitter (the qube object)
            :param event: Event name (``'domain-import-volume'``)
            :param name: Destination volume name
            :param source: Source volume

        .. event:: features-request (subject, event, *, untrusted_features)

            The domain is performing a features request.

            :param subject: Event emitter (the qube object)
            :param event: Event name (``'features-request'``)
            :param untrusted_features: :py:class:`dict` containing the feature \
            request

            The content of the `untrusted_features` variable is, as the name
            implies, **UNTRUSTED**. The remind this to programmer, the variable
            name has to be exactly as provided.

            It is up to the extensions to decide, what to do with request,
            ranging from plainly ignoring the request to verbatim copy into
            :py:attr:`features` with only minimal sanitisation.

            Handler for this event may be asynchronous.

        .. event:: firewall-changed (subject, event)

            Firewall was changed.

            :param subject: Event emitter (the qube object)
            :param event: Event name (``'firewall-changed'``)

        .. event:: net-domain-connect (subject, event, vm)

            Fired after connecting a domiain to this vm.

            :param subject: Event emitter (the qube object)
            :param event: Event name (``'net-domain-connect'``)
            :param vm: The domain that was just connected.

            On the `vm` object there was probably ``property-set:netvm`` fired
            earlier.

        .. event:: template-postinstall (subject, event)

            Fired on non-template-based domain (TemplateVM, StandaloneVM) when
            it first reports qrexec presence. This happens at the first
            domain startup just after its installation and is suitable for
            performing various post-installation setup.

            Handler for this event may be asynchronous.
    """  # pylint: disable=too-many-instance-attributes

    #
    # per-class properties
    #

    libvirt_event_dict = _get_libvirt_event_dict()

    #: directory in which domains of this class will reside
    dir_path_prefix = qubes.config.system_path["qubes_appvms_dir"]

    #
    # properties loaded from XML
    #
    bootmode = qubes.property(
        "bootmode",
        type=str,
        load_stage=4,
        default=_default_bootmode,
        doc="Active boot mode for this domain",
    )

    guivm = qubes.VMProperty(
        "guivm",
        load_stage=4,
        allow_none=True,
        default=(lambda self: self.app.default_guivm),
        doc="VM used for Gui",
    )

    audiovm = qubes.VMProperty(
        "audiovm",
        load_stage=4,
        allow_none=True,
        default=(lambda self: self.app.default_audiovm),
        doc="VM used for Audio",
    )

    virt_mode = qubes.property(
        "virt_mode",
        type=str,
        setter=_setter_virt_mode,
        default=_default_virt_mode,
        doc="""Virtualisation mode: full virtualisation ("HVM"),
            or paravirtualisation ("PV"), or hybrid ("PVH").
            TemplateBasedVMs use its template\'s value by default.""",
    )

    installed_by_rpm = qubes.property(
        "installed_by_rpm",
        type=bool,
        setter=qubes.property.bool,
        default=False,
        doc="""If this domain's image was installed from package tracked by
            package manager.""",
    )

    memory = qubes.property(
        "memory",
        type=int,
        setter=_setter_positive_int,
        # fmt: off
        default=default_with_template(
            "memory",
            lambda self: qubes.config.defaults[
                (
                    "hvm_memory"  # type: ignore
                    if self.virt_mode == "hvm"
                    else "memory"
                )
            ],
            active=True,
        ),
        # fmt: on
        doc="Memory currently available for this VM. TemplateBasedVMs use its "
        "template's value by default.",
    )

    maxmem = qubes.property(
        "maxmem",
        type=int,
        setter=_setter_non_negative_int,
        default=_default_maxmem,
        doc="""Maximum amount of memory available for this VM (for the purpose
            of the memory balancer). Set to 0 to disable memory balancing for
            this qube. TemplateBasedVMs use its template\'s value by default
            (unless memory balancing not supported for this qube).""",
    )

    stubdom_mem = qubes.property(
        "stubdom_mem",
        type=int,
        setter=_setter_positive_int,
        default=None,
        doc="Memory amount allocated for the stubdom",
    )

    vcpus = qubes.property(
        "vcpus",
        type=int,
        setter=_setter_positive_int,
        default=default_with_template("vcpus", 2, active=False),
        doc="Number of virtual CPUs for a qube. TemplateBasedVMs use its "
        "template's value by default.",
    )

    # CORE2: swallowed uses_default_kernel
    kernel = qubes.property(
        "kernel",
        type=str,
        setter=_setter_kernel,
        default=default_with_template(
            "kernel", lambda self: self.app.default_kernel, active=False
        ),
        doc="Kernel used by this domain. TemplateBasedVMs use its "
        "template's value by default.",
    )

    # CORE2: swallowed uses_default_kernelopts
    # pylint: disable=no-member
    kernelopts = qubes.property(
        "kernelopts",
        type=str,
        load_stage=4,
        default=_default_kernelopts,
        setter=_setter_kernelopts,
        doc="Kernel command line passed to domain. TemplateBasedVMs use its "
        "template's value by default.",
    )

    debug = qubes.property(
        "debug",
        type=bool,
        default=False,
        setter=qubes.property.bool,
        doc="Turns on debugging features.",
    )

    # XXX what this exactly does?
    # XXX shouldn't this go to standalone VM and TemplateVM, and leave here
    #     only plain property?
    default_user = qubes.property(
        "default_user",
        type=str,
        # pylint: disable=no-member
        default=default_with_template("default_user", "user", active=True),
        setter=_setter_default_user,
        doc="Default user to start applications as. TemplateBasedVMs use its "
        "template's value by default.",
    )

    qrexec_timeout = qubes.property(
        "qrexec_timeout",
        type=int,
        default=default_with_template(
            "qrexec_timeout",
            lambda self: self.app.default_qrexec_timeout,
            active=True,
        ),
        setter=_setter_positive_int,
        doc="""Time in seconds after which qrexec connection attempt is deemed
            failed. Operating system inside VM should be able to boot in this
            time.""",
    )

    shutdown_timeout = qubes.property(
        "shutdown_timeout",
        type=int,
        default=default_with_template(
            "shutdown_timeout",
            lambda self: self.app.default_shutdown_timeout,
            active=True,
        ),
        setter=_setter_positive_int,
        doc="""Time in seconds for shutdown of the VM, after which VM may be
            forcefully powered off. Operating system inside VM should be
            able to fully shutdown in this time.""",
    )

    autostart = qubes.property(
        "autostart",
        default=False,
        type=bool,
        setter=qubes.property.bool,
        doc="""Setting this to `True` means that VM should be autostarted on
            dom0 boot.""",
    )

    allowed_reboots = qubes.property(
        "allowed_reboots",
        load_stage=4,
        type=int,
        setter=setter_allowed_reboots,
        default=default_with_template(
            "allowed_reboots",
            lambda self: self.app.default_allowed_reboots,
            active=True,
        ),
        doc="Number of reboot requests that can be acknowledged",
    )

    allowed_reboots_counter = qubes.property(
        "allowed_reboots_counter",
        type=int,
        clone=False,
        default=0,
        doc="""How many reboots happened since last shutdown""",
    )

    include_in_backups = qubes.property(
        "include_in_backups",
        default=True,
        type=bool,
        setter=qubes.property.bool,
        doc="If this domain is to be included in default backup.",
    )

    backup_timestamp = qubes.property(
        "backup_timestamp",
        default=None,
        type=int,
        doc="Time of last backup of the qube, in seconds since unix epoch",
    )

    default_dispvm = qubes.VMProperty(
        "default_dispvm",
        load_stage=4,
        allow_none=True,
        default=(lambda self: self.app.default_dispvm),
        setter=qubes.vm.setter_disposable_template,
        doc="""Default disposable template to be used for spawning disposable
            qubes for service calls.""",
    )

    management_dispvm = qubes.VMProperty(
        "management_dispvm",
        load_stage=4,
        allow_none=True,
        default=default_with_template(
            "management_dispvm",
            (lambda self: self.app.management_dispvm),
            active=True,
        ),
        setter=qubes.vm.setter_disposable_template,
        doc="""Default disposable template to be used for spawning disposable
            qubes for managing this qube.""",
    )

    updateable = qubes.property(
        "updateable",
        default=(lambda self: not hasattr(self, "template")),
        type=bool,
        setter=qubes.property.forbidden,
        doc="True if this machine may be updated on its own.",
    )

    devices_denied = qubes.property(
        "devices_denied",
        default="",
        type=str,
        setter=_setter_denied_list,
        doc="List of device interface codes that are denied for this VM.",
    )

    # for changes in keyboard_layout, see also the same property in AdminVM
    keyboard_layout = qubes.property(
        "keyboard_layout",
        default=(lambda self: getattr(self.guivm, "keyboard_layout", "us++")),
        type=str,
        setter=_setter_kbd_layout,
        doc="Keyboard layout for this VM",
    )

    #
    # static, class-wide properties
    #

    #
    # properties not loaded from XML, calculated at run-time
    #

    def __str__(self):
        return self.name

    # VMM-related

    @qubes.stateless_property
    def xid(self) -> int:
        """Xen ID.

        Or not Xen, but ID.
        """

        if self._id != -1:
            return self._id
        try:
            if self.is_running():
                self._id: int = int(self.libvirt_domain.ID())
                return self._id

            return -1
        except libvirt.libvirtError as e:
            if e.get_error_code() == libvirt.VIR_ERR_NO_DOMAIN:
                return -1
            self.log.exception(
                "libvirt error code: {!r}".format(e.get_error_code())
            )
            raise

    @qubes.stateless_property
    def stubdom_uuid(self) -> str:
        _stubdom_uuid = self._stubdom_uuid  # type: ignore[has-type]
        assert isinstance(_stubdom_uuid, str)
        if _stubdom_uuid != "":
            return _stubdom_uuid
        stubdom_xid = self.stubdom_xid
        if stubdom_xid == -1:
            return ""
        stubdom_uuid_bytes = self.app.vmm.xs.read(
            "", "/local/domain/{}/vm".format(stubdom_xid)
        )
        assert _vm_uuid_re.match(stubdom_uuid_bytes), "Invalid UUID in XenStore"
        stubdom_uuid = stubdom_uuid_bytes[4:].decode("ascii", "strict")
        self._stubdom_uuid = stubdom_uuid
        return self._stubdom_uuid

    @qubes.stateless_property
    def stubdom_xid(self) -> int:
        _stubdom_xid = self._stubdom_xid  # type: ignore[has-type]
        assert isinstance(_stubdom_xid, int)
        if _stubdom_xid != -1:
            return _stubdom_xid

        if self.virt_mode != "hvm":
            return -1

        if not self.is_running():
            return -1

        if self.app.vmm.xs is None:
            return -1

        stubdom_xid_str = self.app.vmm.xs.read(
            "", "/local/domain/{}/image/device-model-domid".format(self.xid)
        )
        if stubdom_xid_str is None or not stubdom_xid_str.isdigit():
            return -1

        stubdom_xid = int(stubdom_xid_str)
        self._stubdom_xid = stubdom_xid
        return self._stubdom_xid

    @property
    def bootmode_kernelopts(self):
        if self.bootmode == "default":
            return ""
        kernelopts = self.features.check_with_template(
            f"boot-mode.kernelopts.{self.bootmode}", None
        )
        if kernelopts is None:
            default_bootmode = _default_bootmode(self)
            if default_bootmode == "default":
                return ""
            kernelopts = self.features.check_with_template(
                f"boot-mode.kernelopts.{default_bootmode}", None
            )
            if kernelopts is None:
                return ""
        return f" {kernelopts}"

    @property
    def libvirt_domain(self):
        """Libvirt domain object from libvirt.

        May be :py:obj:`None`, if libvirt knows nothing about this domain.
        """

        if self._libvirt_domain is not None:
            return self._libvirt_domain

        if self.app.vmm.offline_mode:
            return None

        try:
            self._libvirt_domain = self.app.vmm.libvirt_conn.lookupByUUIDString(
                str(self.uuid)
            )
        except libvirt.libvirtError as e:
            if e.get_error_code() == libvirt.VIR_ERR_NO_DOMAIN:
                return None
            raise
        return self._libvirt_domain

    @property
    def block_devices(self):
        """Return all :py:class:`qubes.storage.BlockDevice` for current domain
        for serialization in the libvirt XML template as <disk>.
        """
        return self.storage.block_devices()

    @property
    def untrusted_qdb(self):
        """QubesDB handle for this domain."""
        if self._qdb_connection is None and self.is_running():
            import qubesdb  # pylint: disable=import-error

            try:
                self._qdb_connection = qubesdb.QubesDB(self.name)
            except qubesdb.Error:
                # Methods might try to access the qubesdb before it is ready.
                return None
        return self._qdb_connection

    @property
    def dir_path(self):
        """Root directory for files related to this domain"""
        return os.path.join(
            qubes.config.qubes_base_dir, self.dir_path_prefix, self.name
        )

    @property
    def conf_file(self):
        return os.path.join(self.dir_path, "libvirt.xml")

    # network-related

    #
    # constructor
    #

    def __init__(self, app, xml, volume_config=None, **kwargs):
        super().__init__(app, xml, **kwargs)
        self._lifecycle_waiter = {}
        libvirt_events = [
            event["event"] for event in self.libvirt_event_dict.values()
        ]
        for power_event in libvirt_events:
            self._lifecycle_waiter.setdefault(power_event, {}).setdefault(
                "waiter", None
            )

        if volume_config is None:
            volume_config = {}

        if hasattr(self, "volume_config"):
            if xml is not None:
                for node in xml.xpath("volume-config/volume"):
                    name = node.get("name")
                    assert name
                    for key, value in node.items():
                        # pylint: disable=no-member
                        if value == "True":
                            value = True
                        elif value == "False":
                            value = False
                        try:
                            self.volume_config[name][key] = value
                        except KeyError:
                            self.volume_config[name] = {key: value}

            for name, conf in volume_config.items():
                for key, value in conf.items():
                    # pylint: disable=no-member
                    try:
                        self.volume_config[name][key] = value
                    except KeyError:
                        self.volume_config[name] = {key: value}

        elif volume_config:
            raise TypeError(
                "volume_config specified, but {} did not expect that.".format(
                    self.__class__.__name__
                )
            )

        # Init private attrs

        self._libvirt_domain = None
        self._qdb_connection = None
        self._id = -1
        self._stubdom_xid = -1
        self._stubdom_uuid = ""
        self._is_running = None
        self._power_state = None
        self._old_power_state = None
        self._start_time = None
        self._old_xid_for_qmemman = -1

        # We assume a fully halted VM here. The 'domain-init' handler will
        # check if the VM is already running.
        self._domain_stopped_event_received = True
        self._domain_stopped_event_handled = True

        self._domain_stopped_future = None

        # Internal lock to ensure ordering between _domain_stopped_coro() and
        # start(). This should not be accessed anywhere else.
        self._domain_stopped_lock = asyncio.Lock()

        self.skip_unpause_event = None
        self._start_requested = False

        if xml is None:
            # we are creating new VM and attributes came through kwargs
            assert hasattr(self, "qid")
            assert hasattr(self, "name")

        if xml is None:
            # new qube, disable updates check if requested for new qubes
            if not self.app.check_updates_vm:
                self.features["service.qubes-update-check"] = False

        # will be initialized after loading all the properties

        # fire hooks
        if xml is None:
            self.events_enabled = True
        self.fire_event("domain-init")

    def close(self):
        if self._qdb_connection is not None:
            self._qdb_connection.close()
            self._qdb_connection = None
        if self._libvirt_domain is not None:
            self._libvirt_domain = None
        super().close()

    def __lt__(self, other):
        if isinstance(other, qubes.vm.adminvm.AdminVM):
            return False
        return super().__lt__(other)

    def __xml__(self):
        # pylint: disable=no-member
        element = super().__xml__()
        # pylint: enable=no-member

        if hasattr(self, "volumes"):
            volume_config_node = lxml.etree.Element("volume-config")
            for volume in self.volumes.values():
                volume_config_node.append(volume.__xml__())
            element.append(volume_config_node)

        return element

    #
    # event handlers
    #

    @qubes.events.handler("domain-init", "domain-load")
    def on_domain_init_loaded(self, event):
        super().on_domain_init_loaded(event)

        # Initialize VM image storage class;
        # it might be already initialized by a recursive call from a child VM
        if self.storage is None:
            self.storage = qubes.storage.Storage(self)

        if not self.app.vmm.offline_mode and self.is_running():
            import qubesdb  # pylint: disable=import-error

            try:
                self.start_qdb_watch()
            except qubesdb.Error as e:
                self.log.warning("Cannot watch QubesDB: %s", e)
            self._domain_stopped_event_received = False
            self._domain_stopped_event_handled = False

    @qubes.events.handler("domain-feature-set:boot-mode.active")
    def on_feature_bootmode_set(self, event, feature, value, oldvalue=None):
        # pylint: disable=unused-argument
        if value == oldvalue:
            return
        if self.property_is_default("bootmode"):
            self.fire_event("property-reset:bootmode", name="bootmode")

    @qubes.events.handler("property-set:label")
    def on_property_set_label(self, event, name, newvalue, oldvalue=None):
        # pylint: disable=unused-argument
        # icon is calculated based on label
        self.fire_event("property-reset:icon", name="icon")

    @qubes.events.handler("property-pre-set:default_user")
    def on_property_pre_set_default_user(
        self, event, name, newvalue, oldvalue=None
    ):
        # pylint: disable=unused-argument
        # Not in the setter, a stored name must still load
        allowed_chars = set(string.ascii_letters + string.digits + "_-.")
        if (
            not newvalue
            or newvalue.startswith("-")
            or not set(newvalue) <= allowed_chars
        ):
            raise qubes.exc.QubesPropertyValueError(
                self,
                self.property_get_def(name),
                newvalue,
                "Invalid username '{}'".format(newvalue),
            )

    @qubes.events.handler("property-pre-set:kernel")
    def on_property_pre_set_kernel(self, event, name, newvalue, oldvalue=None):
        # pylint: disable=unused-argument
        qubes.app.validate_kernel(self, name, newvalue)

    @qubes.events.handler("property-pre-set:autostart")
    def on_property_pre_set_autostart(
        self, event, name, newvalue, oldvalue=None
    ):
        # pylint: disable=unused-argument
        # workaround https://bugzilla.redhat.com/show_bug.cgi?id=1181922
        if newvalue:
            retcode = subprocess.call(
                [
                    "sudo",
                    "ln",
                    "-sf",
                    "/usr/lib/systemd/system/qubes-vm@.service",
                    "/etc/systemd/system/multi-user.target.wants/qubes-vm@"
                    "{}.service".format(self.name),
                ]
            )
        else:
            retcode = subprocess.call(
                [
                    "sudo",
                    "systemctl",
                    "disable",
                    "qubes-vm@{}.service".format(self.name),
                ]
            )
        if retcode:
            raise qubes.exc.QubesException(
                "Failed to set autostart for VM in systemd"
            )

    @qubes.events.handler("property-pre-reset:autostart")
    def on_property_pre_reset_autostart(self, event, name, oldvalue=None):
        # pylint: disable=unused-argument
        if oldvalue:
            retcode = subprocess.call(
                [
                    "sudo",
                    "systemctl",
                    "disable",
                    "qubes-vm@{}.service".format(self.name),
                ]
            )
            if retcode:
                raise qubes.exc.QubesException(
                    "Failed to reset autostart for VM in systemd"
                )

    @qubes.events.handler("domain-remove-from-disk")
    def on_remove_from_disk(self, event, **kwargs):
        # pylint: disable=unused-argument
        if self.autostart:
            subprocess.call(
                [
                    "sudo",
                    "systemctl",
                    "disable",
                    "qubes-vm@{}.service".format(self.name),
                ]
            )

    @qubes.events.handler("domain-create-on-disk")
    def on_create_on_disk(self, event, **kwargs):
        # pylint: disable=unused-argument
        if self.autostart:
            subprocess.call(
                [
                    "sudo",
                    "systemctl",
                    "enable",
                    "qubes-vm@{}.service".format(self.name),
                ]
            )

    #
    # methods for changing domain state
    #

    async def _ensure_shutdown_handled(self):
        """Make sure previous shutdown is fully handled.
        MUST NOT be called when domain is running.
        """
        async with self._domain_stopped_lock:
            # Don't accept any new stopped event's till a new VM has been
            # created. If we didn't received any stopped event or it wasn't
            # handled yet we will handle this in the next lines.
            self._domain_stopped_event_received = True

            if self._domain_stopped_future is not None:
                # Libvirt stopped event was already received, so cancel the
                # future. If it didn't generate the Qubes events yet we
                # will do it below.
                self._domain_stopped_future.cancel()
                self._domain_stopped_future = None

            if not self._domain_stopped_event_handled:
                # No Qubes domain-stopped events have been generated yet.
                # So do this now.

                # Set this immediately such that we don't generate events
                # twice if an exception gets thrown.
                self._domain_stopped_event_handled = True

                try:
                    await self.fire_event_async("domain-stopped")
                    await self.fire_event_async("domain-shutdown")
                    self.end_lifecycle_waiter(event="STOPPED")
                except Exception as e:
                    self.end_lifecycle_waiter(event="STOPPED", exc=e)
                    raise

    async def cancel_start(self) -> bool:
        if self.startup_task is None:
            return False
        if not self.startup_lock.locked():
            return False
        if self.startup_task.done():
            return False
        self.log.info("Cancelling domain startup")
        self.startup_task.cancel()
        try:
            await self.startup_task
        except (qubes.exc.QubesVMError, asyncio.CancelledError):
            pass
        return True

    async def notify_failed_startup(self, exc: Exception):
        self.log.error("Start failed: %s", str(exc))
        # event values must be ASCII; libvirt errors may be translated
        reason = str(exc).encode("ascii", "backslashreplace").decode("ascii")
        # let anyone receiving domain-pre-start know that startup failed
        await self.fire_event_async("domain-start-failed", reason=reason)

    async def start(
        self, start_guid=True, notify_function=None, mem_required=None
    ):
        """Start domain

        :param bool start_guid: FIXME
        :param collections.abc.Callable notify_function: FIXME
        :param int mem_required: FIXME
        """

        async with self.startup_lock:
            self.startup_task = asyncio.current_task()
            # check if domain wasn't removed in the meantime
            if self not in self.app.domains:
                raise qubes.exc.QubesVMNotFoundError(self.name)
            # Intentionally not used is_running(): eliminate also "Paused",
            # "Crashed", "Halting"
            if self.get_power_state() != "Halted":
                return self

            await self._ensure_shutdown_handled()

            prohibit_rationale = self.features.get("prohibit-start", False)
            if prohibit_rationale:
                await qubes.utils.async_shield(
                    self.fire_event_async(
                        "domain-start-failed",
                        reason="Qube start is prohibited. "
                        f"Rationale: {prohibit_rationale}",
                    )
                )
                raise qubes.exc.QubesException(
                    f"Qube start is prohibited. Rationale: {prohibit_rationale}"
                )

            self.log.info("Starting qube {}".format(self.name))
            self._power_state = "Transient"

            try:
                await self.fire_event_async(
                    "domain-pre-start",
                    pre_event=True,
                    start_guid=start_guid,
                    mem_required=mem_required,
                )
            except Exception as exc:
                await qubes.utils.async_shield(
                    self.notify_failed_startup(exc=exc)
                )
                self._power_state = "Halted"
                raise

            qmemman_client = None
            try:
                for devclass in self.devices:
                    for ass in self.devices[devclass].get_assigned_devices(
                        required_only=True
                    ):
                        for device in ass.devices:
                            if not isinstance(
                                device, qubes.device_protocol.UnknownDevice
                            ):
                                break
                        else:
                            raise qubes.exc.QubesException(
                                f"{devclass.capitalize()} device {ass} "
                                f"not available"
                            )

                await self.storage.verify()

                if self.netvm is not None:
                    # pylint: disable = no-member
                    if self.netvm.qid != 0:
                        if not self.netvm.is_running():
                            await self.netvm.start(
                                start_guid=start_guid,
                                notify_function=notify_function,
                            )

                qmemman_client = await asyncio.to_thread(
                    self.request_mem, mem_required
                )

                await self.storage.start()

            except Exception as exc:
                await qubes.utils.async_shield(
                    self.notify_failed_startup(exc=exc)
                )
                self._power_state = "Halted"
                if qmemman_client:
                    qmemman_client.close()
                raise

            try:
                await self.fire_event_async(
                    "domain-pre-spawn", pre_event=True, start_guid=start_guid
                )

                async with self.change_libvirt_state(event="DEFINED"):
                    self.libvirt_define()

                async with self.change_libvirt_state(event="STARTED"):
                    self.libvirt_domain.createWithFlags(
                        libvirt.VIR_DOMAIN_START_PAUSED,
                    )
                    # before the wait, or vm-stats can see the qube without
                    # them; self.xid is only valid once STARTED is handled
                    self.create_xs_entries(self.libvirt_domain.ID())

                # the above allocates xid, lets announce that
                self.log.info(
                    "Received qid '%s' and xid '%s'", self.qid, self.xid
                )
                self.fire_event("property-reset:xid", name="xid")
                self.fire_event(
                    "property-reset:stubdom_xid", name="stubdom_xid"
                )
                self.fire_event("property-reset:start_time", name="start_time")
            except libvirt.libvirtError as exc:
                # missing IOMMU?
                if (
                    self.virt_mode == "hvm"
                    and list(
                        self.devices["pci"].get_assigned_devices(
                            required_only=True
                        )
                    )
                    and not self.app.host.is_iommu_supported()
                ):
                    exc = qubes.exc.QubesException(
                        "Failed to start an HVM qube with PCI devices assigned "
                        "- hardware does not support IOMMU/VT-d/AMD-Vi"
                    )
                await qubes.utils.async_shield(
                    self.notify_failed_startup(exc=exc)
                )
                self._power_state = "Halted"
                await qubes.utils.async_shield(self.storage.stop())
                raise exc
            except Exception as exc:
                await qubes.utils.async_shield(
                    self.notify_failed_startup(exc=exc)
                )
                self._power_state = "Halted"
                await qubes.utils.async_shield(self.storage.stop())
                raise

            finally:
                if qmemman_client:
                    qmemman_client.close()

            self._domain_stopped_event_received = False
            self._domain_stopped_event_handled = False

            try:
                await self.fire_event_async(
                    "domain-spawn", start_guid=start_guid
                )

                self.log.info("Setting Qubes DB info for the qube")
                await self.start_qubesdb()
                if self.untrusted_qdb is None:
                    # this can happen if vm.is_running() is False
                    raise qubes.exc.QubesException(
                        "qubesdb not connected, VM was killed in the meantime"
                    )
                self.create_qdb_entries()
                self.start_qdb_watch()

                self.log.info("Activating qube")
                self.skip_unpause_event = True
                async with self.change_libvirt_state(event="RESUMED"):
                    self.libvirt_domain.resume()

                if (
                    self.virt_mode == "hvm"
                    and self.features.check_with_template(
                        "stubdom-qrexec", False
                    )
                ):
                    await self.start_qrexec_daemon(stubdom=True)
                await self.start_qrexec_daemon()

                self._power_state = "Running"
                await self.fire_event_async(
                    "domain-start", start_guid=start_guid
                )

            except Exception as exc:  # pylint: disable=bare-except
                await qubes.utils.async_shield(
                    self.notify_failed_startup(exc=exc)
                )
                # This avoids losing the exception if an exception is
                # raised in self.kill(), because the vm is not
                # running or paused
                try:
                    await qubes.utils.async_shield(self.kill())
                except qubes.exc.QubesVMNotStartedError:
                    pass
                raise

        self.startup_task = None
        self.log.info("Started qube")
        return self

    async def send_qmemman(self, rpc: QmemmanComands, *args) -> None:
        """
        Send commands to qmemman socket.
        """
        if not qmemman_present:
            return

        qmemman_client = None
        result = None
        try:
            qmemman_client = qubes.qmemman.client.QMemmanClient()
            result = await asyncio.to_thread(
                getattr(qmemman_client, rpc), *args
            )
        except IOError as e:
            raise IOError("Failed to connect to qmemman: {!s}".format(e))
        finally:
            if qmemman_client:
                qmemman_client.close()
        if not result:
            raise qubes.exc.QubesMemoryError(
                self,
                msg="Couldn't send {!s} qmemman request for domain {!r}".format(
                    rpc, self.name
                ),
            )

    async def save_mem(self) -> None:
        """
        Inform qmemman it should reserve the domain memory to be used later.
        """
        if not qmemman_present:
            return

        old_xid = self.xid
        if old_xid == -1:
            return
        if self._old_xid_for_qmemman == old_xid:
            return
        self._old_xid_for_qmemman = old_xid
        try:
            await self.send_qmemman("save_mem", old_xid)
        except qubes.exc.QubesMemoryError as e:
            self._old_xid_for_qmemman = -1
            self.log.error(e)

    def libvirt_disconnect(self) -> None:
        """
        Handle libvirt disconnection.

        - Clears cached attributes
        """
        self._old_power_state = self._power_state
        self._is_running = None
        self._power_state = None
        self._id = -1
        self._stubdom_xid = -1
        self._stubdom_uuid = ""
        self._start_time = None

    def libvirt_reconnect(self) -> None:
        """
        Handle libvirt reconnection.

        - Fires lifecycle events
        """
        # Reset power_state because it might be cached again in some cases
        # event if libvirt can't connect.
        self._is_running = None
        self._power_state = None
        state = self.get_power_state()
        if self._old_power_state == state:
            return
        self.log.info(
            "Libvirt reconnection received and power state changed: %s -> %s",
            self._old_power_state,
            state,
        )
        event: LibvirtEvents | None = None
        detail: int = 0
        if self.is_halted():
            event = "STOPPED"
        elif self.is_running():
            if self.is_suspended():
                event = "PMSUSPENDED"
            elif self.is_paused():
                event = "SUSPENDED"
            elif self._old_power_state == "Paused":
                event = "RESUMED"
            elif self._old_power_state == "Suspended":
                event = "STARTED"
                detail = libvirt.VIR_DOMAIN_EVENT_STARTED_WAKEUP
            elif self._old_power_state == "Halted":
                # TODO: ben: this can't happen, as explained on
                # https://github.com/QubesOS/qubes-core-admin/pull/921#issuecomment-7170558574
                # And currently, on_libvirt_domain_started just sets the
                # power state, so it isn't useful to call it, but might be
                # useful in the future, to just set some cache. In any case,
                # the previous state _old_power_state might not be halted, but
                # something else, such as [None, "NA", "Running"]. So what we
                # might do, is change the above "elif" to "else".
                event = "STARTED"
                detail = libvirt.VIR_DOMAIN_EVENT_STARTED_BOOTED
        if not event:
            return
        libvirt_event: int = getattr(libvirt, f"VIR_DOMAIN_EVENT_{event}")
        self.on_libvirt_domain_lifecycle(event=libvirt_event, detail=detail)

    def has_lifecycle_waiter(self, event: LibvirtEvents) -> bool:
        """
        Check if state change was already requested.
        """
        return bool(self._lifecycle_waiter[event]["waiter"] is not None)

    @asynccontextmanager
    async def change_libvirt_state(
        self,
        event: LibvirtEvents,
        timeout: int | float | None = 60,
    ):
        """
        Asynchronously wait for libvirt method to complete.

        If ``timeout`` is ``None``, don't wait for the event to arrive. This is
        a behavioral difference with ``asyncio.Timeout``, because we never want
        to wait indefinitely for an event to arrive, so we force callers to
        specify a timeout.
        """
        if not self.has_lifecycle_waiter(event=event):
            self._lifecycle_waiter[event][
                "waiter"
            ] = asyncio.get_running_loop().create_future()
        waiter = self._lifecycle_waiter[event]["waiter"]
        try:
            yield
        except Exception as exc:
            self.end_lifecycle_waiter(event=event, exc=exc)
            raise
        if waiter is None or waiter.done():
            # In case the yield above ends the event.
            return
        if timeout is None:
            return
        await self.await_lifecycle_change(event=event, timeout=timeout)

    async def await_lifecycle_change(
        self,
        event: LibvirtEvents,
        timeout: int | float | None = 60,
    ) -> bool:
        """
        If the lifecycle waiter is set, await its completion and returns
        ``True``, else. If waiter is not set, returns ``False``.
        """
        if not self.has_lifecycle_waiter(event=event):
            return False
        old_cms = self._lifecycle_waiter[event].get("cm", [])
        waiter = self._lifecycle_waiter[event]["waiter"]
        try:
            async with asyncio.timeout(timeout) as context_manager:
                if old_cms:
                    context_manager.reschedule(old_cms[0].when())
                else:
                    self._lifecycle_waiter[event]["cm"] = []
                self._lifecycle_waiter[event]["cm"].append(context_manager)
                # The waiter is cached and reused by later calls; shield it
                # so a timeout or a cancel does not cancel it for them too.
                await asyncio.shield(waiter)
        finally:
            self._lifecycle_waiter[event]["cm"] = []
        return True

    def extend_lifecycle_waiter(
        self, event: LibvirtEvents, timeout: int | float | None
    ):
        """
        Extend the lifecycle waiter.

        Useful when libvirt informs that the requested lifecycle change was
        acknowledged and completed, but Qubes event handlers still have to run,
        and those might be slow, so we don't want to raise timeout for the
        lifecycle change.
        """
        if not self._lifecycle_waiter[event].get("cm", []):
            return
        if timeout is None:
            deadline = None
        else:
            deadline = asyncio.get_running_loop().time() + timeout
        for cm in self._lifecycle_waiter[event]["cm"]:
            cm.reschedule(deadline)

    def end_lifecycle_waiter(
        self, event: LibvirtEvents, exc: BaseException | None = None
    ):
        """
        Set power state waiter's result.
        """
        if self._lifecycle_waiter[event]["waiter"] is not None:
            self._lifecycle_waiter[event]["cm"] = []
            if exc:
                self._lifecycle_waiter[event]["waiter"].set_exception(exc)
            else:
                self._lifecycle_waiter[event]["waiter"].set_result(None)
            self._lifecycle_waiter[event]["waiter"] = None

    def on_libvirt_domain_lifecycle(self, event: int, detail: int) -> None:
        """Handle VIR_DOMAIN_EVENT_ID_LIFECYCLE events from libvirt.

        This is not a Qubes event handler.
        """

        event_dict = self.libvirt_event_dict[event]
        machine_event = event_dict["event"]
        pretty_event = event_dict["pretty"]
        pretty_detail = event_dict["details"][detail]

        self.log.info(
            "Libvirt event received for domain: %s: %s",
            pretty_event,
            pretty_detail,
        )
        # If libvirt event has been received, the event handlers should not
        # timeout.
        self.extend_lifecycle_waiter(event=machine_event, timeout=None)
        if event == libvirt.VIR_DOMAIN_EVENT_DEFINED:
            self.on_libvirt_domain_defined()
        elif event == libvirt.VIR_DOMAIN_EVENT_STARTED:
            self.on_libvirt_domain_started(detail=detail)
        elif event == libvirt.VIR_DOMAIN_EVENT_PMSUSPENDED:
            self.on_libvirt_domain_pmsuspended()
        elif event == libvirt.VIR_DOMAIN_EVENT_SUSPENDED:
            self.on_libvirt_domain_suspended()
        elif event == libvirt.VIR_DOMAIN_EVENT_RESUMED:
            self.on_libvirt_domain_resumed()
        elif event == libvirt.VIR_DOMAIN_EVENT_STOPPED:
            self.on_libvirt_domain_stopped(detail=detail)

    async def end_lifecycle_with_events(
        self, qubes_event: list, libvirt_event: LibvirtEvents
    ):
        """
        Fire qubes power events and finish lifecycle change.
        """
        try:
            for qevent in qubes_event:
                await self.fire_event_async(event=qevent)
        except Exception as e:
            self.end_lifecycle_waiter(event=libvirt_event, exc=e)
            raise
        self.end_lifecycle_waiter(event=libvirt_event)

    def on_libvirt_domain_defined(self):
        """Handle VIR_DOMAIN_EVENT_DEFINED event from libvirt.

        This is not a Qubes event handler.
        """
        if self._is_running is None:
            self._is_running = False
        if self._power_state is None:
            self._power_state = "Halted"
        self.end_lifecycle_waiter(event="DEFINED")

    def on_libvirt_domain_started(self, detail):
        """Handle VIR_DOMAIN_EVENT_STARTED event from libvirt when booted.

        This is not a Qubes event handler.
        """
        self._is_running = True
        if detail == libvirt.VIR_DOMAIN_EVENT_STARTED_BOOTED:
            # Let power state be "Transient/Starting" if set.
            if self._power_state is None:
                self._power_state = "Running"
        elif detail == libvirt.VIR_DOMAIN_EVENT_STARTED_WAKEUP:
            self._power_state = "Running"
            asyncio.ensure_future(self._domain_wokeup_coro())
            return
        self.end_lifecycle_waiter(event="STARTED")

    async def _domain_wokeup_coro(self):
        try:
            if self.features.check_with_template("qrexec", False):
                await asyncio.wait_for(
                    self.run_service_for_stdio(
                        "qubes.SuspendPost",
                        user="root",
                        connection_timeout=qubes.config.suspend_timeout,
                    ),
                    qubes.config.suspend_timeout,
                )
        except subprocess.CalledProcessError as e:
            self.log.warning(
                "qubes.SuspendPost failed with %d (stderr: %s)",
                e.returncode,
                qubes.utils.sanitize_stderr_for_log(e.stderr),
            )
        except asyncio.TimeoutError:
            self.log.warning(
                "qubes.SuspendPost timed out after %d seconds",
                qubes.config.suspend_timeout,
            )
        finally:
            await self.end_lifecycle_with_events(
                qubes_event=["domain-resumed"], libvirt_event="STARTED"
            )

    def on_libvirt_domain_suspended(self):
        """Handle VIR_DOMAIN_EVENT_SUSPENDED events from libvirt.

        This is not a Qubes event handler.
        """
        self._power_state = "Paused"
        asyncio.ensure_future(self._domain_suspended_coro())

    async def _domain_suspended_coro(self):
        await self.end_lifecycle_with_events(
            qubes_event=["domain-paused"], libvirt_event="SUSPENDED"
        )

    def on_libvirt_domain_pmsuspended(self):
        """Handle VIR_DOMAIN_EVENT_PMSUSPENDED events from libvirt.

        This is not a Qubes event handler.
        """
        self._power_state = "Suspended"
        asyncio.ensure_future(self._domain_pmsuspended_coro())

    async def _domain_pmsuspended_coro(self):
        await self.end_lifecycle_with_events(
            qubes_event=["domain-suspended"], libvirt_event="PMSUSPENDED"
        )

    def on_libvirt_domain_resumed(self):
        """Handle VIR_DOMAIN_EVENT_RESUMED events from libvirt.

        This is not a Qubes event handler.
        """
        if self.is_fully_usable():
            self._power_state = "Running"
        else:
            self._power_state = "Transient"
        asyncio.ensure_future(self._domain_resumed_coro())

    async def _domain_resumed_coro(self):
        if getattr(self, "skip_unpause_event", False):
            self.skip_unpause_event = False
            self.end_lifecycle_waiter(event="RESUMED")
            return
        await self.end_lifecycle_with_events(
            qubes_event=["domain-unpaused"], libvirt_event="RESUMED"
        )

    def on_libvirt_domain_stopped(self, detail):
        """Handle VIR_DOMAIN_EVENT_STOPPED events from libvirt.

        This is not a Qubes event handler. Instead we do some sanity checks
        and synchronization with start() and then emits Qubes events.
        """
        self._is_running = False
        self._power_state = "Halted"
        self._start_time = None

        if self._domain_stopped_event_received:
            # ignore this event - already triggered by subsequent start()
            # or libvirt reconnect
            return
        self._domain_stopped_event_received = True

        asyncio.ensure_future(self._domain_stopped_coro(detail=detail))

    async def _domain_stopped_coro(self, detail):
        async with self._domain_stopped_lock:

            assert not self._domain_stopped_event_handled

            # In case domain stop was triggered outside of qubesd.
            await self.cancel_start()

            # Set this immediately such that we don't generate events twice if
            # an exception gets thrown.
            self._domain_stopped_event_handled = True

            try:
                if detail == libvirt.VIR_DOMAIN_EVENT_STOPPED_REBOOT:
                    self._check_and_increment_reboot_counter()
                    self.log.info(
                        "Reboot requested, allowed to start: %s",
                        self._start_requested,
                    )

                if self._start_requested:
                    await self.save_mem()
                    self.libvirt_domain.destroy()
                elif detail == libvirt.VIR_DOMAIN_EVENT_STOPPED_REBOOT:
                    self.libvirt_domain.destroy()

                self._id = -1
                self._stubdom_xid = -1
                self._stubdom_uuid = ""

                while self.get_power_state() == "Halting":
                    await asyncio.sleep(0.25)
                await self.fire_event_async("domain-stopped")
                await self.fire_event_async("domain-shutdown")
                if self._start_requested:
                    self._start_requested = False
                    self.log.info("Starting domain after domain stop")
                    asyncio.ensure_future(self.start())
                else:
                    del self.allowed_reboots_counter
                self.end_lifecycle_waiter(event="STOPPED")
            except Exception as e:
                self.end_lifecycle_waiter(event="STOPPED", exc=e)
                raise

    def _check_and_increment_reboot_counter(self) -> None:
        """
        Check if qube is allowed to reboot. If positive, increment counter and
        set ``_start_requested`` to truthy.

        Unsafe to be called multiple times, as it doesn't only check the
        counter, but also increments it, so call it only when necessary.
        """
        if not self.allowed_reboots:
            return
        if (
            self.allowed_reboots != -1
            and self.allowed_reboots_counter + 1 > self.allowed_reboots
        ):
            self.log.warning(
                "Skipping reboot as 'allowed_reboots_counter' (%d) exceeded "
                "'allowed_reboots' (%d)",
                self.allowed_reboots_counter + 1,
                self.allowed_reboots,
            )
            if not self.property_is_default("allowed_reboots_counter"):
                del self.allowed_reboots_counter
            return
        self.allowed_reboots_counter += 1
        self._start_requested = True

    @qubes.events.handler("domain-stopped")
    async def on_domain_stopped(self, _event, **_kwargs):
        """Cleanup after domain was stopped"""
        try:
            await self.storage.stop()
        except qubes.exc.StoragePoolException:
            self.log.exception("Failed to stop storage")
        self._qdb_connection = None
        self.fire_event("property-reset:xid", name="xid")
        self.fire_event("property-reset:stubdom_xid", name="stubdom_xid")
        self.fire_event("property-reset:start_time", name="start_time")

    async def shutdown(self, force=False, wait=False, timeout=None):
        """Shutdown domain.

        :param force: ignored
        :param wait: wait for shutdown to complete
        :param timeout: shutdown wait timeout (for *wait* = True), defaults to
            :py:attr:`shutdown_timeout`
        :raises qubes.exc.QubesVMNotStartedError: \
            when domain is already shut down.

        If shutdown has been called before and not been awaited, and a second
        call is made with ``wait=False``, the second call will wait for all
        shutdown event handling to complete.
        """
        event = "STOPPED"
        if await self.await_lifecycle_change(event=event):
            return self

        self.log.info("Begin shutting down")

        cancelled_start = await self.cancel_start()
        if await self.await_lifecycle_change(event=event):
            return self

        if self.is_halted():
            if cancelled_start:
                self.log.debug(
                    "Qube is halted and canceled startup, skipping "
                    "QubesVMNotStarted exception"
                )
                return None
            raise qubes.exc.QubesVMNotStartedError(self)

        try:
            await self.fire_event_async(
                "domain-pre-shutdown", pre_event=True, force=force
            )
        except Exception as ex:
            if not isinstance(ex, qubes.exc.QubesVMInUseError):
                self._is_running = None
                self._power_state = None
            await self.fire_event_async(
                "domain-shutdown-failed", reason=str(ex)
            )
            raise

        if await self.await_lifecycle_change(event=event):
            return self

        try:
            is_preload = getattr(self, "is_preload", False)
            if self.is_paused() and not force and not is_preload:
                raise qubes.exc.QubesVMNotRunningError(self)
            if self.is_paused():
                return await self.kill()
        except Exception as ex:
            await self.fire_event_async(
                "domain-shutdown-failed", reason=str(ex)
            )
            raise

        # Some libvirt actions have a global lock on a domain, blocking
        # a lot of libvirt operations and even qubesd. When possible to
        # act without it, do so to avoid the whole qubesd hanging.
        if self.app.vmm.is_xen:
            command = ["xl", "shutdown", "-F", self.name]
        else:
            uri = self.app.vmm.libvirt_conn_uri
            command = ["virsh", "-c", uri, "shutdown", self.name]
        if wait and timeout is None:
            timeout = self.shutdown_timeout

        try:
            try:
                self._power_state = "Halting"
                async with self.change_libvirt_state(
                    event=event, timeout=timeout
                ):
                    proc = await asyncio.create_subprocess_exec(
                        *command,
                        stdin=asyncio.subprocess.DEVNULL,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.STDOUT,
                    )
                    stdout, _ = await proc.communicate()
                    await proc.wait()
                    if proc.returncode:
                        raise subprocess.CalledProcessError(
                            proc.returncode,
                            command,
                            output=stdout,
                        )
            except asyncio.TimeoutError:
                raise qubes.exc.QubesVMShutdownTimeoutError(self)
            except subprocess.CalledProcessError as e:
                self.log.error(
                    "Attempted {!s} with subprocess but exited with "
                    "error code: {!s}: {!r}".format(
                        "shutdown",
                        e.returncode,
                        qubes.utils.sanitize_stderr_for_log(e.output),
                    )
                )
                raise qubes.exc.QubesVMShutdownTimeoutError(self)
        except Exception as ex:  # pylint: disable=broad-exception-caught
            self._is_running = None
            self._power_state = None
            is_timeout = isinstance(ex, qubes.exc.QubesVMShutdownTimeoutError)
            if (is_timeout and not self.is_halted()) or not is_timeout:
                await self.fire_event_async(
                    "domain-shutdown-failed", reason=str(ex)
                )
                raise

        self.log.info("Completed shutdown")
        return self

    async def kill(self):
        """Forcefully shutdown (destroy) domain.

        :raises qubes.exc.QubesVMNotStartedError: \
            when domain is already shut down.
        """
        event = "STOPPED"
        if await self.await_lifecycle_change(event=event):
            return

        self.log.info("Begin kill")

        cancelled_start = await self.cancel_start()

        if await self.await_lifecycle_change(event=event):
            return

        if not self.is_running() and not self.is_paused():
            if cancelled_start:
                self.log.debug(
                    "Qube is halted and canceled startup, skipping "
                    "QubesVMNotStarted exception"
                )
                return
            raise qubes.exc.QubesVMNotStartedError(self)

        self._power_state = "Halting"
        try:
            async with self.change_libvirt_state(event=event):
                self.libvirt_domain.destroy()
        except libvirt.libvirtError as e:
            if e.get_error_code() == libvirt.VIR_ERR_OPERATION_INVALID:
                self._is_running = False
                self._power_state = "Halted"
                raise qubes.exc.QubesVMNotStartedError(self)
            self._is_running = None
            self._power_state = None
            raise
        self.log.info("Complete kill")

    async def suspend(self):
        """Suspend (pause) domain.

        :raises qubes.exc.QubesVMNotRunningError: \
            when domain is already shut down.
        """
        event = "PMSUSPENDED"
        if await self.await_lifecycle_change(event=event):
            return self

        if self.is_suspended():
            return self

        if not self.is_running() or self.is_paused():
            raise qubes.exc.QubesVMNotRunningError(self)

        if self.features.check_with_template("qrexec", False):
            try:
                await asyncio.wait_for(
                    self.run_service_for_stdio("qubes.SuspendPre", user="root"),
                    qubes.config.suspend_timeout,
                )
            except subprocess.CalledProcessError as e:
                self.log.warning(
                    "qubes.SuspendPre failed with %d (stderr: %s), suspending "
                    "anyway",
                    e.returncode,
                    qubes.utils.sanitize_stderr_for_log(e.stderr),
                )
            except asyncio.TimeoutError:
                self.log.warning(
                    "qubes.SuspendPre timed out after %d seconds, suspending "
                    "anyway",
                    qubes.config.suspend_timeout,
                )

        if await self.await_lifecycle_change(event=event):
            return self

        try:
            async with self.change_libvirt_state(event=event):
                self.libvirt_domain.pMSuspendForDuration(
                    libvirt.VIR_NODE_SUSPEND_TARGET_MEM,
                    0,
                    0,
                )
        except libvirt.libvirtError as e:
            if e.get_error_code() == libvirt.VIR_ERR_OPERATION_UNSUPPORTED:
                # OS inside doesn't support full suspend, just pause it
                await self.pause()
            else:
                self.log.warning("Failed to suspend qube")
                raise

        return self

    async def pause(self):
        """Pause (suspend) domain."""
        event = "SUSPENDED"
        if await self.await_lifecycle_change(event=event):
            return self

        if self.is_paused():
            return self

        if not self.is_running() or self.is_suspended():
            raise qubes.exc.QubesVMNotRunningError(self)

        await self.fire_event_async("domain-pre-paused", pre_event=True)

        if await self.await_lifecycle_change(event=event):
            return self

        async with self.change_libvirt_state(event=event):
            self.libvirt_domain.suspend()
        return self

    async def resume(self):
        """Resume suspended domain.

        :raises qubes.exc.QubesVMNotSuspendedError: when machine is not paused
        :raises qubes.exc.QubesVMError: when machine is suspended
        """
        event = "STARTED"
        if await self.await_lifecycle_change(event=event):
            return self

        if not (self.is_suspended() or self.is_paused()):
            raise qubes.exc.QubesVMNotSuspendedError(self)

        if self.is_paused():
            return await self.unpause()

        if await self.await_lifecycle_change(event=event):
            return self

        async with self.change_libvirt_state(event=event):
            self.libvirt_domain.pMWakeup()
        return self

    async def unpause(self):
        """Resume (unpause) a domain"""
        event = "RESUMED"
        if await self.await_lifecycle_change(event=event):
            return self

        if not self.is_paused():
            raise qubes.exc.QubesVMNotPausedError(self)

        await self.fire_event_async("domain-pre-unpaused", pre_event=True)

        if await self.await_lifecycle_change(event=event):
            return self

        async with self.change_libvirt_state(event=event):
            self.libvirt_domain.resume()
        return self

    async def run_service(
        self,
        service,
        source=None,
        user=None,
        *,
        stubdom=False,
        filter_esc=False,
        autostart=False,
        gui=False,
        connection_timeout=None,
        **kwargs,
    ):
        """Run service on this VM

        :param str service: service name
        :param qubes.vm.qubesvm.QubesVM source: source domain as presented to
            this VM
        :param str user: username to run service as
        :param bool filter_esc: filter escape sequences to protect terminal \
            emulator
        :param bool autostart: if :py:obj:`True`, machine will be started if \
            it is not running
        :param bool gui: when autostarting, also start gui daemon
        :param int connection_timeout: override default qrexec connection
            timeout (in seconds)
        :rtype: asyncio.subprocess.Process

        .. note::
            User ``root`` is redefined to ``SYSTEM`` in the Windows agent code
        """

        # UNSUPPORTED from previous incarnation:
        #   localcmd, wait, passio*, notify_function, `-e` switch
        #
        # - passio* and friends depend on params to command (like in stdlib)
        # - the filter_esc is orthogonal to passio*
        # - input: see run_service_for_stdio
        # - wait has no purpose since this is asynchronous
        # - notify_function is gone

        source = "dom0" if source is None else self.app.domains[source].name

        name = self.name + "-dm" if stubdom else self.name

        if user is None:
            user = self.get_default_user()

        if self.is_paused():
            # XXX what about autostart?
            raise qubes.exc.QubesVMNotRunningError(
                self, "Domain {!r} is paused".format(self.name)
            )
        if not self.is_running():
            if not autostart:
                raise qubes.exc.QubesVMNotRunningError(self)
            await self.start(start_guid=gui)

        if not self.is_qrexec_running(stubdom=stubdom):
            raise qubes.exc.QubesVMError(
                self, "Domain {!r}: qrexec not connected".format(name)
            )

        await self.fire_event_async(
            "domain-cmd-pre-run", pre_event=True, start_guid=gui
        )

        return await asyncio.create_subprocess_exec(
            qubes.config.system_path["qrexec_client_path"],
            "-d",
            str(name),
            *(("-w", str(connection_timeout)) if connection_timeout else ()),
            *(("-t", "-T") if filter_esc else ()),
            "{}:QUBESRPC {} {}".format(user, service, source),
            **kwargs,
        )

    async def run_service_for_stdio(self, *args, input=None, **kwargs):
        """Run a service, pass an optional input and return (stdout, stderr).

        Raises an exception if return code != 0.

        *args* and *kwargs* are passed verbatim to :py:meth:`run_service`.

        .. warning::
            There are some combinations if stdio-related *kwargs*, which are
            not filtered for problems originating between the keyboard and the
            chair.
        """  # pylint: disable=redefined-builtin

        kwargs.setdefault("stdin", subprocess.PIPE)
        kwargs.setdefault("stdout", subprocess.PIPE)
        kwargs.setdefault("stderr", subprocess.PIPE)
        if kwargs["stdin"] == subprocess.PIPE and input is None:
            # workaround for https://bugs.python.org/issue39744
            input = b""
        p = await self.run_service(*args, **kwargs)

        # this one is actually a tuple, but there is no need to unpack it
        stdouterr = await p.communicate(input=input)

        if p.returncode:
            raise subprocess.CalledProcessError(
                p.returncode, args[0], *stdouterr
            )

        return stdouterr

    async def run(self, command, user=None, **kwargs):
        """Run a shell command inside the domain using qrexec.

        This method is a coroutine.
        """  # pylint: disable=redefined-builtin

        if user is None:
            user = self.get_default_user()

        return await asyncio.create_subprocess_exec(
            qubes.config.system_path["qrexec_client_path"],
            "-d",
            str(self.name),
            "{}:{}".format(user, command),
            **kwargs,
        )

    async def run_for_stdio(self, *args, input=None, **kwargs):
        """Run a shell command inside the domain using qrexec.

        This method is a coroutine.
        """  # pylint: disable=redefined-builtin

        kwargs.setdefault("stdin", subprocess.PIPE)
        kwargs.setdefault("stdout", subprocess.PIPE)
        kwargs.setdefault("stderr", subprocess.PIPE)
        if kwargs["stdin"] == subprocess.PIPE and input is None:
            # workaround for https://bugs.python.org/issue39744
            input = b""
        p = await self.run(*args, **kwargs)
        stdouterr = await p.communicate(input=input)

        if p.returncode:
            raise subprocess.CalledProcessError(
                p.returncode, args[0], *stdouterr
            )

        return stdouterr

    def is_memory_balancing_possible(self):
        """Check if memory balancing can be enabled.
        Reasons to not enable it:
        - have PCI devices
        - balloon driver not present

        We don't have a reliable way to detect the second point, but good
        heuristic is HVM virt_mode (PV and PVH require OS support, and it does
        include the balloon driver) and lack of qrexec/meminfo-writer service
        support (no qubes tools installed).
        """
        if not self.app.vmm.is_xen:
            return False
        if list(self.devices["pci"].get_assigned_devices()):
            return False
        if self.virt_mode == "hvm":
            # if VM announce any supported service
            features_set = set(self.features)
            template = getattr(self, "template", None)
            while template is not None:
                features_set.update(template.features)
                template = getattr(template, "template", None)
            supported_services = any(
                f.startswith("supported-service.") for f in features_set
            )
            if not self.features.check_with_template("qrexec", False) or (
                supported_services
                and not self.features.check_with_template(
                    "supported-service.meminfo-writer", False
                )
            ):
                return False
        return True

    @property
    def kernel_path(self):
        if not self.kernel:
            if self.virt_mode == "pvh":
                return os.path.join(
                    qubes.config.qubes_base_dir,
                    qubes.config.system_path["qubes_kernels_base_dir"],
                    "pvgrub2-pvh",
                    "vmlinuz",
                )
            if self.virt_mode == "pv":
                return os.path.join(
                    qubes.config.qubes_base_dir,
                    qubes.config.system_path["qubes_kernels_base_dir"],
                    "pvgrub2",
                    "vmlinuz",
                )
            return None
        return self.storage.kernels_dir + "/vmlinuz"

    @property
    def initramfs_path(self):
        if not self.kernel:
            return None
        initramfs_path = self.storage.kernels_dir + "/initramfs"
        if not os.path.exists(initramfs_path):
            return None
        return initramfs_path

    def is_kernel_from_vm(self):
        """Does the kernel is really a bootloader loading the kernel
        from within the VM?"""
        if self.virt_mode == "hvm":
            return not self.kernel
        if self.virt_mode == "pvh":
            return not self.kernel or self.kernel == "pvgrub2-pvh"
        if self.virt_mode == "pv":
            return not self.kernel or self.kernel == "pvgrub2"
        assert False

    @property
    def use_memory_hotplug(self):
        """Use memory hotplug for memory balancing.
        This is preferred if supported, because it has less initial overhead
        and reduces Xen's attack surface.
        This needs to be supported by the VM's kernel.
        """
        if not self.app.vmm.is_xen:
            return False
        feature = self.features.check_with_template("memory-hotplug", None)
        if feature is not None:
            return bool(feature)
        # if not explicitly set, check if support is advertised
        # for dom0-provided kernel - check there
        # Do not enable automatically for HVM, as qemu isn't happy about that -
        # emulated devices won't work (DMA issues?); but still allow enabling
        # manually in that case (with the feature above).
        if self.virt_mode == "hvm":
            return False
        if not self.is_kernel_from_vm():
            return (
                pathlib.Path(self.storage.kernels_dir)
                / "memory-hotplug-supported"
            ).exists()
        # otherwise - check advertised VM's features
        feature = self.features.check_with_template(
            "supported-feature.memory-hotplug", None
        )
        if feature is not None:
            return bool(feature)
        return False

    def get_boot_mem(self, mem_required=None):
        if not qmemman_present:
            return None

        if mem_required is None:
            if self.virt_mode == "hvm":
                if self.stubdom_mem:
                    stubdom_mem = self.stubdom_mem
                else:
                    if self.features.check_with_template("linux-stubdom", True):
                        stubdom_mem = 128  # from libxl_create.c
                    else:
                        stubdom_mem = 28  # from libxl_create.c
                stubdom_mem += 16  # video ram
            else:
                stubdom_mem = 0

            initial_memory = self.memory
            mem_required = int(initial_memory + stubdom_mem) * 1024 * 1024

        mem_required_with_overhead = (
            mem_required
            + MEM_OVERHEAD_BASE
            + self.vcpus * MEM_OVERHEAD_PER_VCPU
        )
        maxmem = self.maxmem if self.maxmem else self.memory
        if self.virt_mode != "pv":
            # extra overhead to account (possibly future hotplug) memory
            # 2 pages per 1MB of RAM, see
            # libxl__get_required_paging_memory()
            mem_required_with_overhead += maxmem * 8192

        return mem_required_with_overhead

    def request_mem(self, mem_required=None):
        if not qmemman_present:
            return None

        mem_boot = self.get_boot_mem(mem_required=mem_required)
        qmemman_client = qubes.qmemman.client.QMemmanClient()
        try:
            if self._old_xid_for_qmemman > 0:
                got_memory = qmemman_client.claim_mem(
                    self._old_xid_for_qmemman, mem_boot
                )
                self._old_xid_for_qmemman = -1
            else:
                got_memory = qmemman_client.request_mem(mem_boot)
        except IOError as e:
            raise IOError("Failed to connect to qmemman: {!s}".format(e))

        if not got_memory:
            qmemman_client.close()
            raise qubes.exc.QubesMemoryError(self)

        return qmemman_client

    @staticmethod
    async def start_daemon(*command, input=None, **kwargs):
        """Start a daemon for the VM

        This function take care to run it as appropriate user.

        :param command: command to run (array for
            :py:meth:`subprocess.check_call`)
        :param kwargs: args for :py:meth:`subprocess.check_call`
        :return: None
        """  # pylint: disable=redefined-builtin

        if os.getuid() == 0:
            # try to always have VM daemons running as normal user, otherwise
            # some files (like clipboard) may be created as root and cause
            # permission problems
            qubes_group = grp.getgrnam("qubes")
            command = ["runuser", "-u", qubes_group.gr_mem[0], "--"] + list(
                command
            )
        p = await asyncio.create_subprocess_exec(*command, **kwargs)
        stdout, stderr = await p.communicate(input=input)
        if p.returncode:
            raise subprocess.CalledProcessError(
                p.returncode, command, output=stdout, stderr=stderr
            )

    async def start_qrexec_daemon(self, stubdom=False):
        """Start qrexec daemon.

        :raises OSError: when starting fails.
        """

        self.log.debug("Starting the qrexec daemon")
        if stubdom:
            qrexec_args = [
                "-u",
                self.stubdom_uuid,
                "--",
                str(self.stubdom_xid),
                self.name + "-dm",
                "root",
            ]
        else:
            qrexec_args = [
                "-u",
                str(self.uuid),
                "--",
                str(self.xid),
                self.name,
                self.get_default_user(),
            ]

        if not self.debug:
            qrexec_args.insert(0, "-q")

        qrexec_env = os.environ.copy()
        if not self.features.check_with_template("qrexec", False):
            self.log.debug(
                "Starting the qrexec daemon in background, because of features"
            )
            qrexec_env["QREXEC_STARTUP_NOWAIT"] = "1"
        else:
            qrexec_env["QREXEC_STARTUP_TIMEOUT"] = str(self.qrexec_timeout)

        try:
            await self.start_daemon(
                qubes.config.system_path["qrexec_daemon_path"],
                *qrexec_args,
                env=qrexec_env,
                stderr=subprocess.PIPE,
            )
        except subprocess.CalledProcessError as err:
            if err.returncode == 3:
                raise qubes.exc.QubesVMError(
                    self,
                    "Cannot connect to qrexec agent for {} seconds, "
                    "see /var/log/xen/console/guest-{}.log for details".format(
                        self.qrexec_timeout, self.name
                    ),
                )
            raise qubes.exc.QubesVMError(
                self, "qrexec-daemon startup failed: " + err.stderr.decode()
            )

    async def start_qubesdb(self):
        """Start QubesDB daemon.

        :raises OSError: when starting fails.
        """

        # drop old connection to QubesDB, if any
        self._qdb_connection = None

        self.log.info("Starting Qubes DB")
        try:
            await self.start_daemon(
                qubes.config.system_path["qubesdb_daemon_path"],
                str(self.xid),
                self.name,
            )
        except subprocess.CalledProcessError:
            raise qubes.exc.QubesException("Cannot execute qubesdb-daemon")

    async def create_on_disk(self, pool=None, pools=None):
        """Create files needed for VM."""

        self.log.info("Creating directory: {0}".format(self.dir_path))
        os.makedirs(self.dir_path, mode=0o775, exist_ok=True)

        if pool or pools:
            # pylint: disable=attribute-defined-outside-init
            self.volume_config = _patch_volume_config(
                self.volume_config, pool, pools
            )
            self.storage = qubes.storage.Storage(self)

        try:
            await self.storage.create()
        except:
            try:
                await self.storage.remove()
                os.rmdir(self.dir_path)
            except:  # pylint: disable=bare-except
                self.log.exception(
                    "failed to cleanup {} after failed qube "
                    "creation".format(self.dir_path)
                )
            raise

        # fire hooks
        await self.fire_event_async("domain-create-on-disk")

    async def remove_from_disk(self):
        """Remove domain remnants from disk."""
        if not self.is_halted():
            raise qubes.exc.QubesVMNotHaltedError(
                self,
                "Can't remove VM {!s}, because it's in state {!r}.".format(
                    self, self.get_power_state()
                ),
            )

        # make sure shutdown is handled before removing anything, but only if
        # handling is pending; if not, we may be called from within
        # domain-shutdown event of a DispVM, which would deadlock
        if not self._domain_stopped_event_handled:
            await self._ensure_shutdown_handled()

        await self.fire_event_async("domain-remove-from-disk")
        try:
            await self.storage.remove()
        finally:
            try:
                # TODO: make it async?
                shutil.rmtree(self.dir_path)
            except FileNotFoundError:
                pass

        if not self.features.check_with_template("no-logs-cleanup", False):
            self.remove_logs()

    def remove_logs(self):
        """Remove log files of this qube (and of its stubdomain) in dom0.

        Only files named after exactly this qube are removed, see
        :py:data:`qubes.config.qube_log_files`. Errors are only logged.
        """
        names = (self.name, self.name + "-dm")
        for log_dir, patterns in qubes.config.qube_log_files.items():
            files = "|".join(
                re.escape(pattern.format(name))
                for pattern in patterns
                for name in names
                # libvirt's own log lives next to per-qube ones
                if pattern.format(name) != "libxl-driver.log"
            )
            files_re = re.compile(
                r"\A(?:" + files + r")"
                r"(?:\.old|\.[0-9]+|-[0-9]+)?"
                r"(?:\.gz|\.xz|\.bz2|\.zst)?\Z"
            )
            try:
                entries = list(os.scandir(log_dir))
            except FileNotFoundError:
                continue
            except OSError as e:
                self.log.warning("Failed to list %s: %s", log_dir, e)
                continue
            for entry in entries:
                if not files_re.match(entry.name):
                    continue
                try:
                    # skip symlinks and anything else that is not a file
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    os.unlink(entry.path)
                except FileNotFoundError:
                    pass
                except OSError as e:
                    self.log.warning(
                        "Failed to remove log file %s: %s", entry.path, e
                    )

    async def clone_disk_files(
        self,
        src,
        pool=None,
        pools=None,
    ):
        """Clone files from other vm.

        :param qubes.vm.qubesvm.QubesVM src: source VM
        """

        # If the current vm name is not a part of `self.app.domains.keys()`,
        # then the current vm is in creation process. Calling
        # `self.is_halted()` at this point, would instantiate libvirt, we want
        # avoid that.
        if self.name in self.app.domains.keys() and not self.is_halted():
            raise qubes.exc.QubesVMNotHaltedError(
                self, "Cannot clone a running domain {!r}".format(self.name)
            )

        msg = "Destination {!s} already exists".format(self.dir_path)
        assert not os.path.exists(self.dir_path), msg

        self.log.info("Creating directory: {0}".format(self.dir_path))
        os.makedirs(self.dir_path, mode=0o775, exist_ok=True)

        if pool or pools:
            # pylint: disable=attribute-defined-outside-init
            self.volume_config = _patch_volume_config(
                self.volume_config, pool, pools
            )

        self.storage = qubes.storage.Storage(self)
        await self.storage.clone(src)
        await self.storage.verify()
        # pylint: disable=use-implicit-booleaness-not-comparison
        assert self.volumes != {}

        # fire hooks
        await self.fire_event_async("domain-clone-files", src=src)

    def libvirt_undefine(self):
        """Undefine domain object in libvirt"""
        try:
            if self.libvirt_domain:
                self.libvirt_domain.undefine()
        except libvirt.libvirtError as e:
            if e.get_error_code() != libvirt.VIR_ERR_NO_DOMAIN:
                raise
        if self._libvirt_domain is not None:
            self._libvirt_domain.close()
            self._libvirt_domain = None

    #
    # methods for querying domain state
    #

    # state of the machine

    def get_default_user(self):
        """Return a user account name suitable for use as a default user.

        Usually returns the value of the default_user property, but also
        allows boot modes to override the default user.
        """
        if self.bootmode == "default":
            return self.default_user
        bootmode_default_user = self.features.check_with_template(
            f"boot-mode.default-user.{self.bootmode}", None
        )
        if bootmode_default_user is None:
            return self.default_user
        return bootmode_default_user

    def init_power_state(self, is_running, power_state):
        """
        Sets initial power state during qubesd startup. See
        ``qubes.app.Qubes.init_power_state``.
        """
        self.log.info(
            "Setting initial power state to %s (running=%s)",
            power_state,
            is_running,
        )
        self._is_running = is_running
        self._power_state = power_state

    def get_power_state(self):
        """
        Get cached power state as a string.
        """
        self.set_power_state()
        return self._power_state

    def set_power_state(self):
        """Return power state description string.

        Return value may be one of those:

        =============== ========================================================
        return value    meaning
        =============== ========================================================
        ``"Halted"``    Machine is not active.
        ``"Transient"`` Machine is in process of starting. This state will be
                        deprecated in the future in favor of ``"Starting"``.
        ``"Running"``   Machine is ready and running.
        ``"Paused"``    Machine is paused.
        ``"Suspended"`` Machine is S3-suspended.
        ``"Halting"``   Machine is in process of shutting down.
        ``"Crashed"``   Machine crashed and is unusable, probably because of
                        bug in dom0.
        ``"NA"``        Machine is in unknown state (most likely libvirt domain
                        is undefined).
        =============== ========================================================

        Click on method name to see its documentation.

        .. graphviz::

            digraph {
                rankdir=LR;

                node [
                    fontname="sans-serif",
                    shape=box,
                    style="rounded,filled",
                    color="darkslategray",
                    fillcolor="aliceblue",
                ];

                edge [
                    fontname="mono",
                    color="lightslategray",
                ];

                NA        [fillcolor="lightgray", color="dimgray"];
                Halted    [fillcolor="lightgray", color="black"];
                Transient [fillcolor="lightblue", color="blue"];
                Running   [fillcolor="palegreen", color="forestgreen"];
                Paused    [fillcolor="lightyellow", color="yellow"];
                Suspended [fillcolor="lavenderblush", color="purple"];
                Crashed   [fillcolor="mistyrose", color="red"];
                Halting   [fillcolor="lightcoral", color="red"];

                // From NA/Halted/Transient
                NA -> Halted;
                Halted -> NA [constraint=false];
                Halted -> Transient -> Running [
                    label="start()",
                    URL="#qubes.vm.qubesvm.QubesVM.start",
                    color="blue",
                    constraint=true,
                ];
                Transient -> Halted [
                    label="domain-start-failed",
                    URL="#event-domain-start-failed",
                    color="black",
                    constraint=true,
                ];

                // From Running
                Running -> Halting [
                    label="shutdown()",
                    URL="#qubes.vm.qubesvm.QubesVM.shutdown",
                    constraint=false,
                    color="red",
                ];
                Running -> Halting [
                    label="kill()",
                    URL="#qubes.vm.qubesvm.QubesVM.kill",
                    color="red",
                    constraint=false,
                ];
                Running -> Paused [
                    label="pause()",
                    URL="#qubes.vm.qubesvm.QubesVM.pause",
                    color="yellow",
                    constraint=true,
                ];
                Running -> Suspended [
                    label="suspend()",
                    URL="#qubes.vm.qubesvm.QubesVM.suspend",
                    color="purple",
                    constraint=true,
                ];
                Running -> Crashed [
                    color="black",
                    constraint=false,
                ];
                Running -> Halted [
                    label="shutdown without API",
                    color="black",
                    constraint=false,
                ];

                // From Paused/Suspended
                Paused -> Running [
                    label="unpause()",
                    URL="#qubes.vm.qubesvm.QubesVM.unpause",
                    color="yellow",
                    constraint=false,
                ];
                Paused -> Halting [
                    label="kill()",
                    URL="#qubes.vm.qubesvm.QubesVM.kill",
                    color="red4",
                    constraint=true,
                ];
                Suspended -> Running [
                    label="resume()",
                    URL="#qubes.vm.qubesvm.QubesVM.resume",
                    color="purple",
                    constraint=false,
                ];
                Suspended -> Halting [
                    label="kill()",
                    URL="#qubes.vm.qubesvm.QubesVM.kill",
                    color="red4",
                    constraint=true,
                ];

                // From Halting
                Halting -> Halted [
                    color="black",
                    constraint=true,
                ];
                Halting -> Running [
                    label="domain-shutdown-failed",
                    URL="#event-domain-shutdown-failed",
                    color="blue",
                    constraint=true,
                ];

                // From Crashed
                Crashed -> Halted [
                    color="black",
                    constraint=false,
                ];


                subgraph cluster_inactive {
                    label="Inactive (no ID)"
                    color="gray"
                    { rank=""; Halted; NA; }
                }

                subgraph cluster_active {
                    label="Active (has ID)"
                    color="dodgerblue"
                    { rank="same"; Running; }
                    subgraph cluster_transition {
                        label="Transition"
                        style="dashed"
                        color="lightskyblue"
                        { rank="sink"; Transient; Halting; Crashed; }
                    }
                    subgraph cluster_suspended {
                        label="Suspended"
                        style="rounded"
                        color="plum"
                        { rank="sink"; Paused; Suspended; }
                    }
                }
            }

        .. seealso::

            http://wiki.libvirt.org/page/VM_lifecycle
                Description of VM life cycle from the point of view of libvirt.

            https://libvirt.org/html/libvirt-libvirt-domain.html#virDomainState
                Libvirt's enum describing precise state of a domain.
        """  # pylint: disable=too-many-return-statements

        if self.app.vmm.offline_mode:
            self._power_state = "Halted"
            return

        if self.libvirt_domain is None:
            self._power_state = "Halted"
            return

        if self._power_state not in [None, "NA"]:
            return

        try:
            if not self.is_running():
                self._power_state = "Halted"
                return
            self._power_state = "Running"
            state = self.libvirt_domain.state()[0]
            state_dict = {
                libvirt.VIR_DOMAIN_PAUSED: "Paused",  # 0x3
                libvirt.VIR_DOMAIN_SHUTDOWN: "Halting",  # 0x4
                libvirt.VIR_DOMAIN_SHUTOFF: "Halted",  # 0x5
                libvirt.VIR_DOMAIN_CRASHED: "Crashed",  # 0x6
                libvirt.VIR_DOMAIN_PMSUSPENDED: "Suspended",  # 0x7
            }
            if state in state_dict:
                self._power_state = state_dict[state]
        except libvirt.libvirtError as e:
            if e.get_error_code() != libvirt.VIR_ERR_NO_DOMAIN:
                raise
            self._power_state = "NA"

    def is_halted(self):
        """ Check whether this domain's state is 'Halted'
            :returns: :py:obj:`True` if this domain is halted, \
                :py:obj:`False` otherwise.
            :rtype: bool
        """
        return self.get_power_state() == "Halted"

    def is_running(self):
        """Check whether this domain is active. This is not the same as
        ``Running`` power state, it only means the qube has a libvirt ID.

        :returns: :py:obj:`True` if this domain is started, \
            :py:obj:`False` otherwise.
        :rtype: bool
        """

        if self.app.vmm.offline_mode:
            return False

        if self.libvirt_domain is None:
            self._is_running = False
            return self._is_running

        if self._is_running is None:
            self._is_running = bool(self.libvirt_domain.isActive())
        return self._is_running

    def is_paused(self):
        """Check whether this domain is paused.

        :returns: :py:obj:`True` if this domain is paused, \
            :py:obj:`False` otherwise.
        :rtype: bool
        """

        return self.get_power_state() == "Paused"

    def is_suspended(self):
        """Check whether this domain is suspended.

        :returns: :py:obj:`True` if this domain is suspended, \
            :py:obj:`False` otherwise.
        :rtype: bool
        """

        return self.get_power_state() == "Suspended"

    def is_qrexec_running(self, stubdom=False):
        """Check whether qrexec for this domain is available.

        :returns: :py:obj:`True` if qrexec is running, \
            :py:obj:`False` otherwise.
        :rtype: bool
        """
        if self.xid < 0:
            return False
        name = self.name + "-dm" if stubdom else self.name
        return os.path.exists("/var/run/qubes/qrexec.%s" % name)

    def is_fully_usable(self):
        return all(self.fire_event("domain-is-fully-usable"))

    @qubes.events.handler("domain-is-fully-usable")
    def on_domain_is_fully_usable(self, event):
        """Check whether domain is running and sane.

        Currently this checks for running qrexec.
        """  # pylint: disable=unused-argument

        if self.features.check_with_template("qrexec", False):
            # Running gui-daemon implies also VM running
            yield self.is_qrexec_running()
        else:
            yield True

    # memory and disk

    def get_mem(self):
        """Get memory assigned to VM.

        :returns: Memory assigned in KiB.
        :rtype: int
        """
        if not self.is_running():
            return 0
        try:
            return self.libvirt_domain.memoryStats()["actual"]
        except libvirt.libvirtError as e:
            if e.get_error_code() in (
                # qube no longer exists
                libvirt.VIR_ERR_NO_DOMAIN,
                # libxl_domain_info failed (race condition from isActive)
                libvirt.VIR_ERR_INTERNAL_ERROR,
            ):
                return 0
            self.log.exception(
                "libvirt error code: {!r}".format(e.get_error_code())
            )
            raise

    def get_mem_static_max(self):
        """Get maximum memory available to VM.

        :returns: Memory limit in KiB.
        :rtype: int
        """
        return self.maxmem * 1024

    def get_cputime(self):
        """Get total CPU time burned by this domain since start.

        :returns: CPU time usage [FIXME unit].
        :rtype: FIXME
        """

        if self.libvirt_domain is None:
            return 0

        if self.libvirt_domain is None:
            return 0
        if not self.is_running():
            return 0

        try:
            if not self.is_running():
                return 0

            # this does not work, because libvirt
            # return self.libvirt_domain.getCPUStats(
            #      libvirt.VIR_NODE_CPU_STATS_ALL_CPUS, 0)[0]['cpu_time']/10**9

            return self.libvirt_domain.info()[4]

        except libvirt.libvirtError as e:
            if e.get_error_code() in (
                # qube no longer exists
                libvirt.VIR_ERR_NO_DOMAIN,
                # libxl_domain_info failed (race condition from isActive)
                libvirt.VIR_ERR_INTERNAL_ERROR,
            ):
                return 0

            self.log.exception(
                "libvirt error code: {!r}".format(e.get_error_code())
            )
            raise

    # miscellanous

    @qubes.stateless_property
    def start_time(self) -> int:
        """Tell when machine was started.

        :rtype: int
        """
        if self._start_time is not None:
            return self._start_time
        if not self.is_running():
            return 0
        # TODO shouldn't this be qubesdb?
        start_time = self.app.vmm.xs.read(
            "", "/vm/{}/start_time".format(self.uuid)
        )
        if not start_time:
            return 0
        self._start_time = int(float(start_time))
        return self._start_time

    @property
    def kernelopts_common(self):
        """Kernel options which should be used in addition to *kernelopts*
        property.

        This is specific to kernel (and initrd if any)
        """
        if not self.kernel:
            return ""
        if self.features.check_with_template("os", None) == "Linux":
            base_kernelopts = "systemd.machine_id=" + self.uuid.hex + " "
        else:
            base_kernelopts = ""
        kernels_dir = self.storage.kernels_dir

        kernelopts_path = os.path.join(
            kernels_dir, "default-kernelopts-common.txt"
        )
        if os.path.exists(kernelopts_path):
            with open(kernelopts_path, encoding="ascii") as f_kernelopts:
                result = base_kernelopts + f_kernelopts.read().rstrip("\n\r")
        else:
            result = (
                base_kernelopts + qubes.config.defaults["kernelopts_common"]
            )
        no_nomodeset = self.features.check_with_template("no-nomodeset", None)
        if no_nomodeset is None:
            # automatically skip nomodeset if a GPU is attached
            for dev_ass in self.devices["pci"].get_assigned_devices():
                for intf in dev_ass.device.interfaces:
                    if intf.category == DeviceCategory.Display:
                        no_nomodeset = True
                        break
        if no_nomodeset:
            result = " ".join(
                opt for opt in result.split(" ") if opt != "nomodeset"
            )

        return result

    #
    # free-form text for descriptions, notes, comments, remarks, etc.
    #

    @property
    def notes_file(self) -> str:
        """Notes file name within /var/lib/qubes (per each qube sub-dir)"""
        return "notes.txt"

    def get_notes(self) -> str:
        """Read the notes file and return its content"""
        try:
            with open(
                os.path.join(self.dir_path, self.notes_file), encoding="utf8"
            ) as fd:
                return fd.read()
        except FileNotFoundError:
            return ""
        except Exception as exc:
            raise qubes.exc.QubesException(
                "Failed to read notes file: " + str(exc)
            )

    def set_notes(self, notes: str):
        """Write to notes file. Return True on success, False on error"""
        try:
            with open(
                os.path.join(self.dir_path, self.notes_file),
                "w",
                encoding="utf8",
            ) as fd:
                fd.write(notes)
        except Exception as exc:
            raise qubes.exc.QubesException(
                "Failed to write notes file: " + str(exc)
            )

    #
    # helper methods
    #

    def create_xs_entries(self, xid: int):
        # TODO: Currently the whole qmemman is quite Xen-specific, so stay with
        # xenstore for it until decided otherwise
        if qmemman_present and self.maxmem:
            xs_basedir = f"/local/domain/{xid}"
            for key in ["meminfo", "swapinfo"]:
                self.app.vmm.xs.write("", f"{xs_basedir}/memory/{key}", "")
                self.app.vmm.xs.set_permissions(
                    "", f"{xs_basedir}/memory/{key}", [{"dom": xid}]
                )
            if self.use_memory_hotplug:
                self.app.vmm.xs.write(
                    "",
                    f"{xs_basedir}/memory/hotplug-max",
                    str(self.maxmem * 1024),
                )

    def create_qdb_entries(self):
        """Create entries in Qubes DB."""
        # pylint: disable=no-member

        self.untrusted_qdb.write("/name", self.name)
        self.untrusted_qdb.write("/type", self.__class__.__name__)
        self.untrusted_qdb.write("/default-user", self.get_default_user())
        self.untrusted_qdb.write("/qubes-vm-updateable", str(self.updateable))
        self.untrusted_qdb.write(
            "/qubes-vm-persistence", "full" if self.updateable else "rw-only"
        )
        self.untrusted_qdb.write("/qubes-debug-mode", str(int(self.debug)))
        try:
            self.untrusted_qdb.write(
                "/qubes-base-template", get_active_template(self).name
            )
        except AttributeError:
            self.untrusted_qdb.write("/qubes-base-template", "")

        self.untrusted_qdb.write(
            "/qubes-random-seed", base64.b64encode(qubes.utils.urandom(64))
        )

        if self.provides_network:
            # '/qubes-netvm-network' value is only checked for being non empty
            self.untrusted_qdb.write("/qubes-netvm-network", str(self.gateway))
            self.untrusted_qdb.write("/qubes-netvm-gateway", str(self.gateway))
            if self.gateway6:  # pylint: disable=using-constant-test
                self.untrusted_qdb.write(
                    "/qubes-netvm-gateway6", str(self.gateway6)
                )
            self.untrusted_qdb.write("/qubes-netvm-netmask", str(self.netmask))

            for i, addr in zip(("primary", "secondary"), self.dns):
                self.untrusted_qdb.write("/qubes-netvm-{}-dns".format(i), addr)

        self.update_qdb_netvm_entries()

        tzname = qubes.utils.get_timezone()
        if tzname and not self.features.check_with_template(
            "anon-timezone", False
        ):
            self.untrusted_qdb.write("/qubes-timezone", tzname)
        else:
            self.untrusted_qdb.rm("/qubes-timezone")

        self.untrusted_qdb.write("/qubes-block-devices", "")
        self.untrusted_qdb.write("/qubes-usb-devices", "")

        self.fire_event("domain-qdb-create")

    @qubes.events.handler("property-pre-set:maxmem")
    def on_property_pre_set_maxmem(self, event, name, newvalue, oldvalue=None):
        # pylint: disable=unused-argument
        if newvalue == oldvalue:
            return
        # Necessary for it to reflect the current state for clients to query.
        if not self.is_halted() and not self.use_memory_hotplug:
            raise qubes.exc.QubesVMNotHaltedError(
                self,
                "Can't change maxmem of VM {!s}, because it isn't Halted and "
                "memory hotplug is forbidden".format(self),
            )

    @qubes.events.handler("property-set:maxmem")
    def on_property_set_maxmem(self, event, name, newvalue, oldvalue=None):
        # pylint: disable=unused-argument
        if not newvalue or newvalue == oldvalue:
            return
        if not (
            qmemman_present and self.use_memory_hotplug and self.is_running()
        ):
            return
        self.app.vmm.xs.write(
            "",
            f"/local/domain/{self.xid}/memory/hotplug-max",
            str(newvalue * 1024),
        )

    def update_qdb_netvm_entries(self):
        """Update only network-related QubesDB entries.
        Called on NetVM changes to avoid resetting unrelated entries
        such as keyboard layout. See QubesOS/qubes-issues#9892"""
        if self.netvm is not None:
            self.untrusted_qdb.write("/qubes-mac", str(self.mac))
            self.untrusted_qdb.write("/qubes-ip", str(self.visible_ip))
            self.untrusted_qdb.write(
                "/qubes-netmask", str(self.visible_netmask)
            )
            self.untrusted_qdb.write(
                "/qubes-gateway", str(self.visible_gateway)
            )
            for i, addr in zip(("primary", "secondary"), self.dns):
                self.untrusted_qdb.write("/qubes-{}-dns".format(i), str(addr))
            if self.visible_ip6:
                self.untrusted_qdb.write("/qubes-ip6", str(self.visible_ip6))
            if self.visible_gateway6:
                self.untrusted_qdb.write(
                    "/qubes-gateway6", str(self.visible_gateway6)
                )
        else:
            # netvm set to None — remove network entries
            for key in (
                "/qubes-mac",
                "/qubes-ip",
                "/qubes-netmask",
                "/qubes-gateway",
                "/qubes-primary-dns",
                "/qubes-secondary-dns",
                "/qubes-ip6",
                "/qubes-gateway6",
            ):
                self.untrusted_qdb.rm(key)

    # TODO async; update this in constructor
    def libvirt_define(self):
        """Re-initialise :py:attr:`libvirt_domain`."""
        if self.app.vmm.offline_mode:
            return
        domain_config = self.create_config_file()
        try:
            self._libvirt_domain = self.app.vmm.libvirt_conn.defineXML(
                domain_config
            )
        except libvirt.libvirtError as e:
            if (
                e.get_error_code() == libvirt.VIR_ERR_OS_TYPE
                and e.get_str2() == "hvm"
            ):
                raise qubes.exc.QubesVMError(
                    self,
                    "HVM qubes are not supported on this machine. "
                    "Check BIOS settings for VT-x/AMD-V extensions.",
                )
            raise

    #
    # workshop -- those are to be reworked later
    #

    async def delay(self, delay: float | int, coros: list[Awaitable]) -> None:
        """
        Delay awaitables gathering until the delay is met.

        :param float|int delay: Delay in seconds (can be fractional).
        :param list[Awaitable] coros: Awaitables to gather.
        """
        self.log.debug(
            "Scheduled awaitables to run after '%s' seconds: %s",
            f"{delay:.1f}",
            repr(coros),
        )
        await asyncio.sleep(delay)
        await asyncio.gather(*coros)


def _clean_volume_config(config):
    common_attributes = [
        "name",
        "pool",
        "size",
        "rw",
        "snap_on_start",
        "save_on_stop",
        "source",
    ]
    return {k: v for k, v in config.items() if k in common_attributes}


def _patch_pool_config(config, pool=None, pools=None):
    assert pool is not None or pools is not None
    is_snapshot = config["snap_on_start"]
    is_rw = config["rw"]

    name = config["name"]

    if pool and not is_snapshot and is_rw:
        config["pool"] = str(pool)
    elif pool:
        pass
    elif pools and name in pools.keys():
        if not is_snapshot:
            config["pool"] = str(pools[name])
        else:
            msg = (
                "Snapshot volume {0!s} must be in the same pool as its "
                "origin ({0!s} volume of template),"
                "cannot move to pool {1!s} ".format(name, pools[name])
            )
            raise qubes.exc.QubesException(msg)
    return config


def _patch_volume_config(volume_config, pool=None, pools=None):
    assert not (
        pool and pools
    ), "You can not pass pool & pools parameter at same time"
    assert pool or pools

    result = {}

    for name, config in volume_config.items():
        # copy only the subset of volume_config key/values
        dst_config = _clean_volume_config(config)

        if pool is not None or pools is not None:
            dst_config = _patch_pool_config(dst_config, pool, pools)

        result[name] = dst_config

    return result
