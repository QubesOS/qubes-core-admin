#
# The Qubes OS Project, https://www.qubes-os.org/
#
# Copyright (C) 2010-2016  Joanna Rutkowska <joanna@invisiblethingslab.com>
# Copyright (C) 2013-2016  Marek Marczykowski-Górecki
#                              <marmarek@invisiblethingslab.com>
# Copyright (C) 2014-2018  Wojtek Porczyk <woju@invisiblethingslab.com>
# Copyright (C) 2019 Frédéric Pierret <frederic.pierret@qubes-os.org>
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
import qubes.config
import qubes.ext
import qubes.exc
import qubes.vm.adminvm

PROTECTED_FEATURES = (
    "gui-allow-fullscreen",
    "gui-override-redirect-protection",
    "gui-override-redirect",
    "gui-secure-copy-sequence",
    "gui-secure-paste-sequence",
    "gui-allow-utf8-titles",
    "gui-max-clipboard-size",
    "gui-max-clipboard-image-size",
    "gui-events-max-delay",
    "gui-windows-count-limit",
    "gui-startup-timeout",
    "gui-trayicon-mode",
    "gui-window-background-color",
)


class GUI(qubes.ext.Extension):
    # pylint: disable=too-few-public-methods,unused-argument
    @staticmethod
    def attached_vms(vm):
        for domain in vm.app.domains:
            if hasattr(domain, "guivm") and domain.guivm is vm:
                yield domain

    @staticmethod
    def send_gui_mode(vm):
        vm.run_service(
            "qubes.SetGuiMode",
            input=(
                "SEAMLESS"
                if vm.features.get("gui-seamless", False)
                else "FULLSCREEN"
            ),
        )

    @staticmethod
    def displays_itself(vm, guivm, default_guivm):
        seen = set()
        while guivm is not None:
            if guivm is vm:
                return True
            if guivm in seen:
                return True
            seen.add(guivm)
            if not hasattr(guivm, "guivm"):
                return False
            if guivm.property_is_default("guivm"):
                guivm = default_guivm
            else:
                guivm = guivm.guivm
        return False

    @qubes.ext.handler("property-pre-set:guivm")
    def on_property_pre_set(
        self, subject, event, name, newvalue, oldvalue=None
    ):
        # pylint: disable=unused-argument
        if self.displays_itself(subject, newvalue, subject.app.default_guivm):
            raise qubes.exc.QubesValueError("Loops in guivm are unsupported")

    @qubes.ext.handler("property-pre-reset:guivm")
    def on_property_pre_reset(self, subject, event, name, oldvalue=None):
        # pylint: disable=unused-argument
        default_guivm = subject.app.default_guivm
        if self.displays_itself(subject, default_guivm, default_guivm):
            raise qubes.exc.QubesValueError("Loops in guivm are unsupported")

    @qubes.ext.handler("property-pre-set:default_guivm", system=True)
    def on_property_pre_set_default_guivm(
        self, app, event, name, newvalue, oldvalue=None
    ):
        # pylint: disable=unused-argument
        if newvalue is None or not hasattr(newvalue, "guivm"):
            return
        if newvalue.property_is_default("guivm"):
            guivm = newvalue
        else:
            guivm = newvalue.guivm
        if self.displays_itself(newvalue, guivm, newvalue):
            raise qubes.exc.QubesValueError("Loops in guivm are unsupported")

    @qubes.ext.handler("domain-load")
    def on_domain_load_guivm_loop_check(self, vm, event):
        # pylint: disable=unused-argument
        # A guivm loop crashes qubesd
        if not hasattr(vm, "guivm"):
            return
        if self.displays_itself(vm, vm.guivm, vm.app.default_guivm):
            vm.log.error(
                "guivm loop detected on '%s' through '%s', removing its guivm",
                vm.name,
                vm.guivm,
            )
            vm.guivm = None

    @qubes.ext.handler("property-reset:guivm")
    def on_property_reset(self, subject, event, name, oldvalue=None):
        newvalue = getattr(subject, "guivm", None)
        self.on_property_set(subject, event, name, newvalue, oldvalue)

    @qubes.ext.handler("property-set:guivm")
    def on_property_set(self, subject, event, name, newvalue, oldvalue=None):
        # Clean other 'guivm-XXX' tags.
        # gui-daemon can connect to only one domain
        tags_list = list(subject.tags)
        found = False
        for tag in tags_list:
            if tag.startswith("guivm-"):
                if newvalue and tag == "guivm-" + newvalue.name:
                    found = True
                    continue
                subject.tags.remove(tag)
        if found:
            return
        if newvalue:
            guivm = "guivm-" + newvalue.name
            subject.tags.add(guivm)

    @qubes.ext.handler("property-set:default_guivm", system=True)
    def on_property_set_default_guivm(
        self, app, event, name, newvalue, oldvalue=None
    ):
        for vm in app.domains:
            if hasattr(vm, "guivm") and vm.property_is_default("guivm"):
                vm.fire_event(
                    "property-set:guivm",
                    name="guivm",
                    newvalue=newvalue,
                    oldvalue=oldvalue,
                )

    @qubes.ext.handler("property-reset:keyboard_layout")
    def on_keyboard_reset(self, vm, event, name, oldvalue=None):
        if not vm.is_running():
            return
        kbd_layout = vm.keyboard_layout
        vm.untrusted_qdb.write("/keyboard-layout", kbd_layout)

    @qubes.ext.handler("property-set:keyboard_layout")
    def on_keyboard_set(self, vm, event, name, newvalue, oldvalue=None):
        if newvalue == oldvalue:
            return
        if vm.is_running():
            vm.untrusted_qdb.write("/keyboard-layout", newvalue)
        attached_vms = [
            domain
            for domain in self.attached_vms(vm)
            if domain.property_is_default("keyboard_layout")
        ]
        for domain in attached_vms:
            domain.fire_event(
                "property-reset:keyboard_layout",
                name="keyboard_layout",
                oldvalue=oldvalue,
            )

    @qubes.ext.handler("domain-init", "domain-load")
    def on_domain_init_load(self, vm, event):
        guivm = getattr(vm, "guivm", None)
        if not guivm:
            return
        if "guivm-" + guivm.name not in vm.tags:
            self.on_property_set(vm, event, name="guivm", newvalue=guivm)

    @qubes.ext.handler("domain-qdb-create")
    def on_domain_qdb_create(self, vm, event):
        for feature in ("gui-videoram-overhead", "gui-videoram-min"):
            try:
                vm.untrusted_qdb.write(
                    "/qubes-{}".format(feature),
                    vm.features.check_with_template_and_adminvm(feature),
                )
            except KeyError:
                pass

        guivm = getattr(vm, "guivm", None)
        gui = bool(guivm and vm.features.get("gui", True))
        vm.untrusted_qdb.write("/qubes-gui-enabled", str(gui))
        # Add GuiVM Xen ID for gui-daemon
        if guivm:
            if vm != vm.guivm:
                vm.untrusted_qdb.write("/keyboard-layout", vm.keyboard_layout)
                if vm.guivm.is_running():
                    vm.untrusted_qdb.write(
                        "/qubes-gui-domain-xid", str(vm.guivm.xid)
                    )

        # Set GuiVM prefix
        if vm.features.get("service.guivm", None):
            guivm_windows_prefix = vm.features.get(
                "guivm-windows-prefix", "GuiVM"
            )
            vm.untrusted_qdb.write(
                "/guivm-windows-prefix", guivm_windows_prefix
            )

    @qubes.ext.handler("domain-tag-add:created-by-*")
    def set_guivm_on_created_by(self, vm, event, tag, **kwargs):
        """Set GuiVM based on 'tag-created-vm-with' and 'set-created-guivm'
        features
        """
        # pylint: disable=unused-argument
        created_by = vm.app.domains[tag.partition("created-by-")[2]]
        if created_guivm := created_by.features.get("set-created-guivm", None):
            vm.guivm = vm.app.domains[created_guivm]

    @qubes.ext.handler("domain-start")
    async def on_domain_start(self, vm, event, **kwargs):
        attached_vms = [
            domain for domain in self.attached_vms(vm) if domain.is_running()
        ]
        for attached_vm in attached_vms:
            gui = bool(attached_vm.features.get("gui", True))
            attached_vm.untrusted_qdb.write("/qubes-gui-enabled", str(gui))
            attached_vm.untrusted_qdb.write(
                "/qubes-gui-domain-xid", str(vm.xid)
            )
        if vm.features.get("input-dom0-proxy", None):
            await asyncio.create_subprocess_exec(
                "/usr/bin/qubes-input-trigger", "--all", "--dom0"
            )

    @qubes.ext.handler(
        "admin-permission:admin.vm.property.Set",
        "admin-permission:admin.vm.property.Reset",
    )
    def on_property_set_or_reset(self, vm, event, arg, **kwargs):
        """Forbid changing guivm except by AdminVM"""
        # pylint: disable=unused-argument
        if arg == "guivm" and not isinstance(vm, qubes.vm.adminvm.AdminVM):
            raise qubes.exc.PermissionDenied(
                "changing this property is prohibited by {}.{}".format(
                    __name__, type(self).__name__
                )
            )

    @qubes.ext.handler(
        "admin-permission:admin.vm.feature.Set",
        "admin-permission:admin.vm.feature.Remove",
    )
    def on_feature_set_or_remove(self, vm, event, arg, dest=None, **kwargs):
        """Forbid changing GUI daemon overrides except by AdminVM or GuiVM"""
        # pylint: disable=unused-argument
        if arg in PROTECTED_FEATURES and not (
            isinstance(vm, qubes.vm.adminvm.AdminVM)
            or getattr(dest, "guivm", None) is vm
        ):
            raise qubes.exc.PermissionDenied(
                "changing this feature is prohibited by {}.{}".format(
                    __name__, type(self).__name__
                )
            )

    @qubes.ext.handler("domain-pre-shutdown")
    def on_domain_pre_shutdown(self, vm, event, **kwargs):
        attached_vms = [
            domain for domain in self.attached_vms(vm) if domain.is_running()
        ]
        if attached_vms and not kwargs.get("force", False):
            raise qubes.exc.QubesVMInUseError(
                self,
                "There are running VMs using this VM as GuiVM: "
                "{}".format(", ".join(vm.name for vm in attached_vms)),
            )
