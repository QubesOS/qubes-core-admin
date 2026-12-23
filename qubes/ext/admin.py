# -*- encoding: utf8 -*-
#
# The Qubes OS Project, http://www.qubes-os.org
#
# Copyright (C) 2017 Wojtek Porczyk <woju@invisiblethingslab.com>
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
import importlib

import qubes.api
import qubes.api.internal
import qubes.exc
import qubes.ext
import qubes.vm
import qubes.vm.adminvm
from qrexec.policy import utils, parser

from qubes.device_protocol import DeviceInfo, DeviceInterface

PROHIBITED_FEATURES = [
    "deferred-netvm-original",
    "preload-dispvm",
    "preload-dispvm-completed",
    "preload-dispvm-in-progress",
]

PROHIBITED_PROPERTIES = [
    "allowed_reboots_counter",
    "active_template",
]


class JustEvaluateAskResolution(parser.AskResolution):
    async def execute(self):
        pass


class JustEvaluateAllowResolution(parser.AllowResolution):
    async def execute(self):
        pass


PROTECTED_TAG_PREFIXES = ("created-by-", "guivm-", "audiovm-", "relayvm-")


class AdminExtension(qubes.ext.Extension):
    # pylint: disable=too-few-public-methods

    def __init__(self):
        super().__init__()
        # during tests, __init__() of the extension can be called multiple
        # times, because there are multiple Qubes() object instances
        if not hasattr(self, "policy_cache"):
            self.policy_cache = utils.PolicyCache(lazy_load=True)
            self.policy_cache.initialize_watcher()

    @qubes.ext.handler(
        "admin-permission:admin.vm.property.Set",
        "admin-permission:admin.vm.property.Reset",
    )
    def on_property_set_or_reset(self, vm, event, arg, **kwargs):
        """Forbid changing specific properties"""
        # pylint: disable=unused-argument
        if arg in PROHIBITED_PROPERTIES:
            raise qubes.exc.PermissionDenied(
                "changing this property is prohibited by {}.{}".format(
                    __name__, type(self).__name__
                )
            )

    @qubes.ext.handler(
        "admin-permission:admin.vm.feature.Set",
        "admin-permission:admin.vm.feature.Remove",
    )
    def on_feature_set_or_remove(self, vm, event, arg, **kwargs):
        """Forbid changing specific features"""
        # pylint: disable=unused-argument
        if arg in PROHIBITED_FEATURES:
            raise qubes.exc.PermissionDenied(
                "changing this feature is prohibited by {}.{}".format(
                    __name__, type(self).__name__
                )
            )

    @qubes.ext.handler(
        "admin-permission:admin.vm.property.Set",
        "admin-permission:admin.vm.property.Reset",
    )
    def on_property_set_or_remove(self, vm, event, arg, **kwargs):
        """Forbid changing specific properties"""
        # pylint: disable=unused-argument
        if arg in PROHIBITED_PROPERTIES:
            raise qubes.exc.PermissionDenied(
                "changing this property is prohibited by {}.{}".format(
                    __name__, type(self).__name__
                )
            )

    @qubes.ext.handler(
        "admin-permission:admin.vm.tag.Set",
        "admin-permission:admin.vm.tag.Remove",
    )
    def on_tag_set_or_remove(self, vm, event, arg, **kwargs):
        """Forbid changing specific tags"""
        # pylint: disable=unused-argument
        if arg.startswith(PROTECTED_TAG_PREFIXES) and not isinstance(
            vm, qubes.vm.adminvm.AdminVM
        ):
            raise qubes.exc.PermissionDenied(
                "changing this tag is prohibited by {}.{}".format(
                    __name__, type(self).__name__
                )
            )

    # TODO create that tag here (need to figure out how to pass mgmtvm name)

    @qubes.ext.handler(
        "admin-permission:admin.vm.List",
        "admin-permission:admin.backup.Info",
    )
    def admin_vm_list(self, vm, event, arg, **kwargs):
        """When called with target 'dom0' (aka "get full list"), exclude domains
        that the caller don't have permission to list
        """
        # pylint: disable=unused-argument

        if vm.klass == "AdminVM":
            # dom0 can always list everything
            return None

        def filter_vms(dest_vm):
            return self.policy_allows(
                vm, "admin.vm.List", "+" + arg, dest_vm.name
            )

        return (filter_vms,)

    @qubes.ext.handler("admin-permission:admin.Events")
    def admin_events(self, vm, event, arg, **kwargs):
        """When called with target 'dom0' (aka "get all events"),
        exclude domains that the caller don't have permission to receive
        events about
        """
        # pylint: disable=unused-argument

        if vm.klass == "AdminVM":
            # dom0 can always list everything
            return None

        def filter_events(event):
            subject, event, kwargs = event
            try:
                dest = subject.name
            except AttributeError:
                # domain-add and similar events fired on the Qubes() object
                if "vm" in kwargs:
                    dest = kwargs["vm"].name
                else:
                    dest = "@adminvm"

            return self.policy_allows(
                vm, "admin.Events", "+" + event.replace(":", "_"), dest
            )

        return (filter_events,)

    @qubes.ext.handler("admin-permission:admin.vm.Stats")
    def admin_vm_stats(self, vm, event, arg, **kwargs):
        """
        Send only the stats the policy allows
        """
        # pylint: disable=unused-argument

        if vm.klass == "AdminVM":
            return None

        def filter_stats(dest):
            return self.policy_allows(vm, "admin.vm.Stats", "+", dest)

        return (filter_stats,)

    def policy_allows(self, source, service, arg, dest):
        """
        Check the policy without asking
        """
        if not hasattr(source, "app"):
            # process cleanup, do not allow anything anymore
            return False
        system_info = qubes.api.internal.SystemInfoCache.get_system_info(
            source.app
        )
        request = parser.Request(
            service,
            arg,
            source.name,
            dest,
            system_info=system_info,
            ask_resolution_type=JustEvaluateAskResolution,
            allow_resolution_type=JustEvaluateAllowResolution,
        )
        try:
            resolution = self.policy_cache.get_policy().evaluate(request)
            # do not consider 'ask' as allow here,
            # this needs to be not interactive
            return isinstance(resolution, parser.AllowResolution)
        except parser.AccessDenied:
            return False

    @qubes.ext.handler("qubes-close", system=True)
    def on_qubes_close(self, app, event, **kwargs):
        """Unregister policy file watches on app.close()."""
        # pylint: disable=unused-argument
        if hasattr(self, "policy_cache"):
            self.policy_cache.cleanup()
            del self.policy_cache

    @staticmethod
    def _validate_creation_tags(value):
        for tag in value.split():
            try:
                qubes.vm.Tags.validate_tag(tag)
            except qubes.exc.QubesInvalidTagError as exc:
                raise qubes.exc.QubesValueError(
                    "tag-created-vm-with must contain only valid tag names"
                ) from exc

    @qubes.ext.handler("domain-feature-pre-set:tag-created-vm-with")
    def on_creation_tags_set(self, _vm, _event, value, **_kwargs):
        """Reject invalid tags when the feature is set."""
        self._validate_creation_tags(value)

    @qubes.ext.handler(
        "admin-permission:admin.vm.Create.*",
        "admin-permission:admin.vm.CreateDisposable",
    )
    def on_create_with_tags(self, vm, event, arg, **_kwargs):
        """Check existing feature values before creating a qube."""
        if (
            event == "admin-permission:admin.vm.CreateDisposable"
            and arg == "preload"
        ):
            return
        self._validate_creation_tags(vm.features.get("tag-created-vm-with", ""))

    @qubes.ext.handler("domain-tag-add:created-by-*")
    def on_tag_add(self, vm, event, tag, **kwargs):
        """Add extra tags based on creators 'tag-created-vm-with' feature"""
        # pylint: disable=unused-argument
        created_by = vm.app.domains[tag.partition("created-by-")[2]]
        tag_with = created_by.features.get("tag-created-vm-with", "")
        for tag_with_single in tag_with.split():
            vm.tags.add(tag_with_single)

    @qubes.ext.handler(
        *(
            f"admin-permission:admin.vm.device.{ep.name}.Attach"
            for ep in importlib.metadata.entry_points(group="qubes.devices")
        )
    )
    def on_device_attach(self, vm, event, dest, arg, device, mode, **kwargs):
        # pylint: disable=unused-argument,too-many-positional-arguments
        # ignore auto-attachment
        if mode != "manual":
            return

        # check if any presented interface is on denied list
        denied = set(DeviceInterface.from_str_bulk(dest.devices_denied))
        if not denied:
            return

        if not isinstance(device, DeviceInfo):
            # failed to load full device info, so we cannot verify its
            # interfaces against the denied list -> reject.
            raise qubes.exc.PermissionDenied(
                "Could not load interfaces to verify against denied list"
            )

        for pattern in denied:
            for devint in device.interfaces:
                if pattern.matches(devint):
                    raise qubes.exc.PermissionDenied(
                        f"Device exposes a banned interface: {devint}"
                    )
