#
# The Qubes OS Project, https://www.qubes-os.org/
#
# Copyright (C) 2010-2015  Joanna Rutkowska <joanna@invisiblethingslab.com>
# Copyright (C) 2011-2015  Marek Marczykowski-Górecki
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
import collections.abc
import copy
import fcntl
import functools
import grp
import itertools
import logging
import os
import random
import sys
import time
import traceback
import uuid
import weakref
from contextlib import suppress

import jinja2
import libvirt

with suppress(ImportError):
    import libvirtaio
import lxml.etree

try:
    import xen.lowlevel.xs  # pylint: disable=wrong-import-order
    import xen.lowlevel.xc  # pylint: disable=wrong-import-order
except ImportError:
    pass

# pylint: disable=wrong-import-position
import qubes
import qubes.ext
import qubes.utils
import qubes.storage
import qubes.storage.reflink
import qubes.vm
import qubes.vm.adminvm
import qubes.vm.qubesvm
import qubes.vm.templatevm

# pylint: enable=wrong-import-position


def _get_libvirt_close_dict() -> dict[int, str]:
    libvirt_close_dict = {}
    libvirt_names = dir(libvirt)
    prefix = "VIR_CONNECT_CLOSE_REASON_"
    for name in libvirt_names:
        if not name.startswith(prefix):
            continue
        reason_id = int(getattr(libvirt, name))
        reason_text = str(name[len(prefix) :].replace("_", " "))
        libvirt_close_dict[reason_id] = reason_text
    return libvirt_close_dict


class VirDomainWrapper:
    # pylint: disable=too-few-public-methods

    def __init__(self, connection, vm):
        self._connection = connection
        self._vm = vm
        self._uuid = self._vm.UUIDString()
        self.log = logging.getLogger(f"vmm.libvirt_conn.dom.{self._vm.name()}")
        self._connection._domains.add(self)

    def reconnect(self) -> None:
        # pylint: disable=protected-access
        self._vm = self._connection._conn.lookupByUUIDString(self._uuid)

    def close(self):
        self._vm = None
        self._connection = None

    def __getattr__(self, attrname):
        attr = getattr(self._vm, attrname)
        if not isinstance(attr, collections.abc.Callable):
            return attr

        @functools.wraps(attr)
        def wrapper(*args, **kwargs):
            # pylint: disable=protected-access
            self._connection._reconnect_if_dead()
            return getattr(self._vm, attrname)(*args, **kwargs)

        del wrapper.__wrapped__
        del attr
        return wrapper


class VirConnectWrapper:
    # pylint: disable=too-few-public-methods
    close_reason = _get_libvirt_close_dict()

    def __init__(self, uri, reconnect_cb=None, disconnect_cb=None):
        self.log = logging.getLogger("vmm.libvirt_conn")
        self._uri = uri
        self._reconnect_cb = reconnect_cb
        self._disconnect_cb = disconnect_cb
        self._domains = weakref.WeakSet()
        self._conn = None
        self.is_alive = False
        self._setup()

    def _setup(self) -> None:
        self._conn = libvirt.open(self._uri)
        self.is_alive = True
        self._conn.setKeepAlive(interval=3, count=3)
        self._conn.registerCloseCallback(self._mark_dead, "watcher")
        self.log.info("Libvirt connection established")

    def close(self):
        self.log.info("Libvirt connection will close as requested")
        if self.is_alive:
            self._conn.unregisterCloseCallback()
        if callable(self._disconnect_cb):
            self._disconnect_cb(self._conn)
        self._conn.close()
        self._conn = None
        self.is_alive = False

    def _mark_dead(self, conn, reason, _opaque) -> None:
        # pylint: disable=unused-argument
        self.log.info(
            "Libvirt connection closed due to %s",
            self.close_reason[reason],
        )
        self.is_alive = False
        if callable(self._disconnect_cb):
            self._disconnect_cb(conn)
        asyncio.ensure_future(self._await_reconnection())

    async def _await_reconnection(self):
        timeout = 10
        sleep = 0.25
        slept = 0
        while not self.is_alive:
            try:
                self._reconnect_if_dead()
            except libvirt.libvirtError as exc:
                code = exc.get_error_code()
                if code != libvirt.VIR_ERR_SYSTEM_ERROR:
                    self.log.exception(
                        "Reconnecting to libvirt failed (%d)", code
                    )
                elif slept >= timeout:
                    self.log.warning(
                        "Reconnecting to libvirt timed out, aborting"
                    )
                    break
            else:
                break
            await asyncio.sleep(sleep)
            slept += sleep

    def _reconnect_if_dead(self) -> bool:
        if self.is_alive:
            return False
        self.log.info("Reconnecting to libvirt")
        self._setup()
        for domain in list(self._domains):
            try:
                domain.reconnect()
            except libvirt.libvirtError as exc:
                code = exc.get_error_code()
                if code == libvirt.VIR_ERR_NO_DOMAIN:
                    domain.log.info("Discarding absent domain")
                    domain.close()
                    self._domains.discard(domain)
                    continue
                domain.log.exception(
                    "Reconnecting domain to libvirt failed (%d)", code
                )
                raise
        if callable(self._reconnect_cb):
            self._reconnect_cb(self._conn)
        return True

    def _wrap_domain(self, ret):
        if isinstance(ret, libvirt.virDomain):
            ret = VirDomainWrapper(self, ret)
        return ret

    def __getattr__(self, attrname):
        attr = getattr(self._conn, attrname)
        if not isinstance(attr, collections.abc.Callable):
            return attr
        if attrname == "close":
            return attr

        @functools.wraps(attr)
        def wrapper(*args, **kwargs):
            if self._reconnect_if_dead():
                return self._wrap_domain(
                    getattr(self._conn, attrname)(*args, **kwargs)
                )
            return self._wrap_domain(attr(*args, **kwargs))

        return wrapper


class VMMConnection:
    """Connection to Virtual Machine Manager (libvirt)"""

    def __init__(
        self,
        offline_mode=None,
        libvirt_reconnect_cb=None,
        libvirt_disconnect_cb=None,
    ):
        """

        :param offline_mode: enable/disable offline mode; default is to
        enable when running in chroot as root, otherwise disable
        :param libvirt_reconnect_cb: callable to be called when connection to
        libvirt is re-established; the callback is called with old connection
        as argument
        """
        if offline_mode is None:
            offline_mode = bool(
                os.getuid() == 0 and os.stat("/") != os.stat("/proc/1/root/.")
            )
        self._offline_mode = offline_mode
        self._libvirt_reconnect_cb = libvirt_reconnect_cb
        self._libvirt_disconnect_cb = libvirt_disconnect_cb

        self._libvirt_conn = None
        self._xs = None
        self._xc = None
        self._libvirt_conn_type = None
        self._libvirt_conn_uri = None
        self._is_xen = False

    @property
    def offline_mode(self):
        """Check or enable offline mode (do not actually connect to vmm)"""
        return self._offline_mode

    def _libvirt_error_handler(self, ctx, error):
        pass

    def init_vmm_connection(self):
        """Initialise connection

        This method is automatically called when getting"""
        if self._libvirt_conn is not None:
            # Already initialized
            return
        if self._offline_mode:
            # Do not initialize in offline mode
            raise qubes.exc.QubesException(
                "VMM operations disabled in offline mode"
            )

        self._libvirt_conn = VirConnectWrapper(
            qubes.config.defaults["libvirt_uri"],
            reconnect_cb=self._libvirt_reconnect_cb,
            disconnect_cb=self._libvirt_disconnect_cb,
        )
        self._libvirt_conn_type = self._libvirt_conn.getType()
        self._libvirt_conn_uri = self._libvirt_conn.getURI()
        if self._libvirt_conn_type == "Xen":
            self._is_xen = True
            if "xen.lowlevel.xs" in sys.modules:
                self._xs = xen.lowlevel.xs.xs()
            if "xen.lowlevel.xc" in sys.modules:
                self._xc = xen.lowlevel.xc.xc()
        libvirt.registerErrorHandler(self._libvirt_error_handler, None)

    @property
    def libvirt_conn(self):
        """Connection to libvirt"""
        self.init_vmm_connection()
        return self._libvirt_conn

    @property
    def libvirt_conn_type(self):
        """Connection type to libvirt"""
        self.init_vmm_connection()
        return self._libvirt_conn_type

    @property
    def libvirt_conn_uri(self):
        """Connection URI to libvirt"""
        self.init_vmm_connection()
        return self._libvirt_conn_uri

    @property
    def is_xen(self):
        self.init_vmm_connection()
        return self._is_xen

    @property
    def xs(self):
        """Connection to Xen Store

        This property is available only when running on Xen.
        """
        if not self.is_xen:
            raise AttributeError(
                "xs object is available under Xen hypervisor only"
            )
        return self._xs

    @property
    def xc(self):
        """Connection to Xen

        This property is available only when running on Xen.
        """
        if not self.is_xen:
            raise AttributeError(
                "xc object is available under Xen hypervisor only"
            )
        return self._xc

    def close(self):
        libvirt.registerErrorHandler(None, None)
        if self._xs:
            self._xs.close()
            self._xs = None
        if self._libvirt_conn:
            self._libvirt_conn.close()
            self._libvirt_conn = None
        self._xc = None  # and pray it will get garbage-collected


class QubesHost:
    """Basic information about host machine

    :param qubes.Qubes app: Qubes application context (must have \
        :py:attr:`Qubes.vmm` attribute defined)
    """

    def __init__(self, app):
        self.app = app

        self._total_mem = None
        self._no_cpus = None

        self._physinfo = None
        self._cpu_arch = None
        self._cpu_family = None
        self._cpu_model = None

    def _fetch(self):
        if self._no_cpus is not None:
            return

        # ['x86_64', 32404, 16, 2995,  1, 1, 16, 1]
        (
            cpu_arch,
            mem_mebibyte,
            no_cpus,
            _mhz,
            _nodes,
            _socket,
            _cores,
            _threads,
        ) = self.app.vmm.libvirt_conn.getInfo()

        self._cpu_arch = cpu_arch
        self._no_cpus = no_cpus

        if self.app.vmm.is_xen:
            self._physinfo = self.app.vmm.xc.physinfo()

        # Avoid rounding differences.
        if self._physinfo:
            self._total_mem = int(self._physinfo["total_memory"])
        else:
            self._total_mem = int(mem_mebibyte) * 1024

        self.app.log.debug(
            "QubesHost: no_cpus={} memory_total={}".format(
                self.no_cpus, self.memory_total
            )
        )
        with suppress(NotImplementedError):
            self.app.log.debug(
                "QubesHost: xen_free_memory={}".format(
                    self.get_free_xen_memory()
                )
            )

    @property
    def no_cpus(self) -> int:
        """Number of CPUs"""
        if self.app.vmm.offline_mode:
            return 42
        self._fetch()
        return self._no_cpus

    @property
    def memory_total(self) -> int:
        """Total memory, in KiB"""
        if self.app.vmm.offline_mode:
            return 2**64 - 1
        self._fetch()
        return self._total_mem

    @property
    def cpu_family_model(self):
        """Get CPU family and model"""
        if self._cpu_family is None or self._cpu_model is None:
            family = None
            model = None
            with open("/proc/cpuinfo", encoding="ascii") as cpuinfo:
                for line in cpuinfo.readlines():
                    line = line.strip()
                    if not line:
                        # take info from the first core
                        break
                    field, value = line.split(":", 1)
                    if field.strip() == "model":
                        model = int(value.strip())
                    elif field.strip() == "cpu family":
                        family = int(value.strip())
            self._cpu_family = family
            self._cpu_model = model
        return self._cpu_family, self._cpu_model

    def get_free_xen_memory(self):
        """Get free memory from Xen's physinfo.

        :raises NotImplementedError: when not under Xen
        """
        if not self.app.vmm.is_xen:
            raise NotImplementedError("This function requires Xen hypervisor")
        self._fetch()
        return int(self._physinfo["free_memory"])

    def is_iommu_supported(self):
        """Check if IOMMU is supported on this platform"""
        if not self.app.vmm.is_xen:
            raise NotImplementedError("This function requires Xen hypervisor")
        self._fetch()
        return "hvm_directio" in self._physinfo["virt_caps"]

    def get_vm_stats(self, previous_time=None, previous=None, only_vm=None):
        """Measure cpu usage for all domains at once.

        If previous measurements are given, CPU usage will be given in
        percents of time. Otherwise, only absolute value (seconds).

        Return a tuple of (measurements_time, measurements),
        where measurements is a dictionary with key: domid, value: dict:

         - ``memory_assigned_usable``:
            - Type: ``int``, unit: ``KiB``.
            - Description: Amount of memory assigned to a qube available to
              use. A qube cannot use more memory than this this value. On
              memory balanced qubes, this value is volatile and controlled by
              qmemman.
            - Usage: This value should only be considered per qube. This value
              should be compared with ``memory_with_swap_used``, to reflect how
              much memory the qube is using from what it has.
         - ``memory_assigned_total``:
            - Type: ``int``, unit: ``KiB``.
            - Description: Amount of memory assigned to a qube in total, this
              includes ``memory_assigned_usable``, plus overhead of
              videoram and whatever else the hypervisor considers, such as
              memory assigned to device model stub domains.
            - Usage: Summing the value of this key from all domains should
              reflect the total amount of memory allocated to all qubes.
         - ``memory_with_swap_used``:
            - Type: ``int``, unit: ``KiB``.
            - Description: Amount of memory the qube alleges to use, including
              swap, can be a lie. On memory balanced qubes, might differ up to
              30MiB of the actual usage. As this value includes swap and the
              qube can lie, it might be bigger than ``memory_assigned_usable``.
            - Usage: This value should be compared with
              ``memory_assigned_usable``, to reflect how much memory the
              qube is using from what it can use. Deduct this value with
              ``swap_used`` to reflect how much memory the qube is
              using internally.
         - ``swap_used``:
            - Type: ``int``, unit: ``KiB``.
            - Description: Amount of swap the qube alleges to use, can be a
              lie. As this value can be lie, it might be bigger than
              ``memory_assigned_usable``. This variable is not set if the
              value of ``memory/swapinfo`` is not set or invalid,
            - Usage: This value should be compared with
              ``memory_with_swap_used`` to determine how much the qube is
              swaping over what it is using of real memory.
         - ``memory_available``:
            - Type: ``int``, unit: ``KiB``.
            - Description: Free memory of the whole system: what qmemman
              could still give to new or growing qubes, 0 when memory is
              short. As it is not about one qube, only dom0's entry has
              it. Missing until qmemman first computes it after boot.
              Updated after each qmemman balance, so it can lag a few
              seconds.
            - Usage: Roughly, a qube can start if the memory it needs to
              boot is below this value.
         - ``online_vcpus``
           - Type: ``int``.
           - Description: Amount of VCPUs assigned.
         - ``cpu_time``
            - Type: ``int``, unit: ``nanosecond``, API broadcasts in
              ``millisecond``.
            - Description: Absolute CPU usage (since its startup).
        - ``cpu_usage``
          - Type: ``int``, percentage.
          - Description: CPU usage in normalized to the number of VCPUs. Will
            be deprecated as it can be calculated on the client.

        Implementation specific (normally device model stub domains):

         - ``online_vcpus_internal``:
            - Type: ``int``
            - Description: Same as description ``online_vcpus``, but only
              consider internal usage.
         - ``cpu_time_internal``:
            - Type: ``int``, unit: ``nanosecond``, API broadcasts in
              ``millisecond``.
            - Description: Same description as ``cpu_time``, but only consider
              internal usage.
         - ``cpu_usage_internal``:
            - Type: ``int``, percentage.
            - Description: Same description as ``cpu_usage``, but only consider
              internal usage.

        Future key(s) deprecation:

        - ``memory_kb``:
           - Type: ``int``, Unit: ``KiB``
           - Description: Amount memory assigned that is usable in the qube.
             Will be deprecated in a future release due to its ambiguous name.
             Prefer the equivalent ``memory_assigned_usable``.

        This function requires Xen hypervisor for detailed overview.

        ..warning:

           This function may return info about implementation-specific VMs,
           like stubdomains for HVM, aggregated to the connected domain.

        :param previous: previous measurement
        :param previous_time: time of previous measurement
        :param only_vm: get measurements only for this VM

        :raises NotImplementedError: when not under Xen
        """
        # pylint: disable=too-many-statements

        if (previous_time is None) != (previous is None):
            raise ValueError(
                "previous and previous_time must be given together (or none)"
            )

        if previous is None:
            previous = {}

        current_time = time.time()
        current = {}
        if only_vm:
            xid = only_vm.xid
            if xid < 0:
                raise qubes.exc.QubesVMNotRunningError(only_vm)
            if self.app.vmm.is_xen:
                if (
                    only_vm_stubdom_xid := getattr(only_vm, "stubdom_xid", -1)
                ) and only_vm_stubdom_xid > 0:
                    if only_vm_stubdom_xid == xid + 1:
                        # Avoid multiple domain_getinfo calls.
                        info = self.app.vmm.xc.domain_getinfo(xid, 2)
                    else:
                        info = self.app.vmm.xc.domain_getinfo(xid, 1)
                        stubdom_info = self.app.vmm.xc.domain_getinfo(
                            only_vm_stubdom_xid, 1
                        )[0]
                        info.append(stubdom_info)
                else:
                    info = self.app.vmm.xc.domain_getinfo(xid, 1)
                if info[0]["domid"] != xid:
                    raise qubes.exc.QubesVMNotRunningError(only_vm)
            else:
                if not only_vm.libvirt_domain:
                    raise qubes.exc.QubesVMNotRunningError(only_vm)
                dom_info = only_vm.libvirt_domain.info()
                info = [
                    {
                        "name": only_vm.name,
                        "domid": only_vm.xid,
                        "maxmem_kb": dom_info[1],
                        "mem_kb": dom_info[2],
                        "online_vcpus": dom_info[3],
                        "cpu_time": dom_info[4],
                        "is_stubdom": False,
                        "hvm": 0,
                    }
                ]
        else:
            if self.app.vmm.is_xen:
                info = self.app.vmm.xc.domain_getinfo(0, 1024)
            else:
                running = self.app.vmm.libvirt_conn.listAllDomains(
                    libvirt.VIR_CONNECT_GET_ALL_DOMAINS_STATS_ACTIVE
                )
                info = []
                for dom in running:
                    dom_info = dom.info()
                    dom_info_dict = {
                        "domid": dom.ID(),
                        "maxmem_kb": dom_info[1],
                        "mem_kb": dom_info[2],
                        "online_vcpus": dom_info[3],
                        "cpu_time": dom_info[4],
                        "is_stubdom": False,
                        "hvm": 0,
                    }
                    if dom_info_dict["domid"] not in previous:
                        dom_name = dom.name()
                        if dom_name == "Domain-0":
                            dom_name = "dom0"
                        dom_info_dict["name"] = dom_name
                    info.append(dom_info_dict)

        cpu_usage_raw_denominator = None
        if previous_time:
            time_diff = current_time - previous_time
            cpu_usage_raw_denominator = 100 / time_diff / 1_000_000_000

        def calculate_cpu_usage_raw(current_cpu_time, previous_cpu_time):
            assert cpu_usage_raw_denominator
            cpu_usage_raw = round(
                (current_cpu_time - previous_cpu_time)
                * cpu_usage_raw_denominator
            )
            if cpu_usage_raw < 0:
                # VM has been rebooted
                return 0
            return cpu_usage_raw

        def query_stubdom_xid(domid) -> int:
            stubdom_xid_str = self.app.vmm.xs.read(
                "",
                f"/local/domain/{domid}/image/device-model-domid",
            )
            if stubdom_xid_str is not None and stubdom_xid_str.isdigit():
                return int(stubdom_xid_str)
            return -1

        def query_xs_memory(domid, key) -> int | None:
            if (
                f"xs_{key}" in current[domid]
                and current[domid][f"xs_{key}"] is False
            ):
                return None
            untrusted_value = self.app.vmm.xs.read(
                "", f"/local/domain/{domid}/memory/{key}"
            )
            if untrusted_value is None:
                current[domid][f"xs_{key}"] = False
                del untrusted_value
                return None
            current[domid][f"xs_{key}"] = True
            if not untrusted_value.isascii() or not untrusted_value.isdigit():
                del untrusted_value
                return None
            value = int(untrusted_value)
            del untrusted_value
            return value

        def query_available_memory() -> int | None:
            try:
                with open(
                    qubes.config.qmemman_avail_mem_file, encoding="ascii"
                ) as file:
                    return max(0, int(file.read())) // 1024
            except (OSError, ValueError):
                return None

        info = sorted(info, key=lambda domain: domain["domid"])
        info = {v["domid"]: v for v in info}
        for domid in info.keys():
            stubdom_xid = -1
            current[domid] = {}

            for key in ["name", "is_stubdom"]:
                if key in info[domid]:
                    current[domid][key] = info[domid][key]

            if domid in previous:
                current[domid]["name"] = previous[domid]["name"]
                if current[domid]["name"] is None:
                    continue
                current[domid]["is_stubdom"] = previous[domid]["is_stubdom"]
                current[domid]["stubdom_xid"] = previous[domid]["stubdom_xid"]
                current[domid]["xs_meminfo"] = previous[domid].get(
                    "xs_meminfo", None
                )
                current[domid]["xs_swapinfo"] = previous[domid].get(
                    "xs_swapinfo", None
                )
                stubdom_xid = current[domid]["stubdom_xid"]
            elif "name" not in current[domid]:
                name = self.app.get_name_from_domid(domid)
                if name == "Domain-0":
                    name = "dom0"
                current[domid]["name"] = name
                if name is None:
                    continue
                if self.app.vmm.is_xen and name.endswith("-dm"):
                    # or check for any value on: /local/domain/ID/device-model
                    current[domid]["is_stubdom"] = True
                else:
                    current[domid]["is_stubdom"] = False
                    if self.app.vmm.is_xen and info[domid]["hvm"]:
                        stubdom_xid = query_stubdom_xid(domid)

            current[domid]["stubdom_xid"] = stubdom_xid
            assert "name" in current[domid]
            assert "is_stubdom" in current[domid]

            if current[domid]["is_stubdom"]:
                current[domid]["cpu_time"] = info[domid]["cpu_time"]
                continue

            current[domid]["memory_assigned_total"] = info[domid]["maxmem_kb"]
            current[domid]["memory_assigned_usable"] = info[domid]["mem_kb"]

            current[domid]["memory_kb"] = current[domid][
                "memory_assigned_usable"
            ]

            if stubdom_xid > 0:
                current[domid]["memory_assigned_total"] += info.get(
                    stubdom_xid, {}
                ).get("maxmem_kb", 0)

            current[domid]["memory_with_swap_used"] = current[domid][
                "memory_assigned_usable"
            ]

            if self.app.vmm.is_xen and not current[domid]["is_stubdom"]:

                meminfo = query_xs_memory(domid, "meminfo")
                if meminfo is not None:
                    current[domid]["memory_with_swap_used"] = meminfo
                    swapinfo = query_xs_memory(domid, "swapinfo")
                    if swapinfo is not None:
                        current[domid]["swap_used"] = swapinfo

            if domid == 0:
                available = query_available_memory()
                if available is not None:
                    current[domid]["memory_available"] = available

            current[domid]["online_vcpus"] = info[domid]["online_vcpus"]
            if stubdom_xid > 0:
                current[domid]["online_vcpus_internal"] = info.get(
                    stubdom_xid, {}
                ).get("online_vcpus", 0)

            current[domid]["cpu_time"] = info[domid]["cpu_time"]
            if stubdom_xid > 0:
                current[domid]["cpu_time_internal"] = info.get(
                    stubdom_xid, {}
                ).get("cpu_time", 0)

            if domid in previous:
                current[domid]["cpu_usage_raw"] = calculate_cpu_usage_raw(
                    current[domid]["cpu_time"], previous[domid]["cpu_time"]
                )
                if stubdom_xid > 0:
                    current[domid]["cpu_usage_raw_internal"] = (
                        calculate_cpu_usage_raw(
                            current[domid]["cpu_time_internal"],
                            previous[domid]["cpu_time_internal"],
                        )
                    )
            else:
                current[domid]["cpu_usage_raw"] = 0
                if stubdom_xid > 0:
                    current[domid]["cpu_usage_raw_internal"] = 0

            if current[domid]["online_vcpus"] > 0:
                current[domid]["cpu_usage"] = (
                    current[domid]["cpu_usage_raw"]
                    // current[domid]["online_vcpus"]
                )
            else:
                current[domid]["cpu_usage"] = 0
            if stubdom_xid > 0:
                if current[domid]["online_vcpus_internal"] > 0:
                    current[domid]["cpu_usage_internal"] = (
                        current[domid]["cpu_usage_raw_internal"]
                        // current[domid]["online_vcpus_internal"]
                    )
                else:
                    current[domid]["cpu_usage_internal"] = 0

        return current_time, current


class VMCollection:
    """A collection of Qubes VMs

    VMCollection supports ``in`` operator. You may test for ``qid``, ``name``
    and whole VM object's presence.

    Iterating over VMCollection will yield machine objects.
    """

    def __init__(self, app):
        self.app = app
        self._dict = {}
        # Recently used disposable IDs: dispid -> destroy seconds since epoch
        self._recent_dispids = {}
        # Avoid reuse of disposable IDs for one week
        self._no_dispid_reuse_period = 7 * 24 * 60 * 60

    def close(self):
        del self.app
        self._dict.clear()
        del self._dict

    def __repr__(self):
        return "<{} {!r}>".format(
            self.__class__.__name__, list(sorted(self.keys()))
        )

    def items(self):
        """Iterate over ``(qid, vm)`` pairs"""
        for qid in self.qids():
            yield (qid, self[qid])

    def qids(self):
        """Iterate over all qids

        qids are sorted by numerical order.
        """

        return iter(sorted(self._dict.keys()))

    keys = qids

    def names(self):
        """Iterate over all names

        names are sorted by lexical order.
        """

        return iter(sorted(vm.name for vm in self._dict.values()))

    def vms(self):
        """Iterate over all machines

        vms are sorted by qid.
        """

        return iter(sorted(self._dict.values()))

    __iter__ = vms
    values = vms

    def add(self, value, _enable_events=True):
        """Add VM to collection

        :param qubes.vm.BaseVM value: VM to add
        :param _enable_events:
        :raises TypeError: when value is of wrong type
        :raises ValueError: when there is already VM which has equal ``qid``
        """

        # this violates duck typing, but is needed
        # for VMProperty to function correctly
        if not isinstance(value, qubes.vm.BaseVM):
            raise TypeError(
                "{} holds only LocalVM instances".format(
                    self.__class__.__name__
                )
            )

        if value.qid in self:
            raise ValueError(
                "This collection already holds VM that has "
                "qid={!r} ({!r})".format(value.qid, self[value.qid])
            )
        if value.name in self:
            raise ValueError(
                "A VM named {!s} already exists".format(value.name)
            )

        self._dict[value.qid] = value
        if _enable_events:
            value.events_enabled = True
            self.app.fire_event("domain-add", vm=value)

        return value

    def __getitem__(self, key):
        if isinstance(key, int):
            return self._dict[key]

        if isinstance(key, str):
            for vm in self:
                if vm.name == key:
                    return vm
            raise KeyError(key)

        if isinstance(key, qubes.vm.BaseVM):
            key = key.uuid

        if isinstance(key, uuid.UUID):
            for vm in self:
                assert isinstance(vm.uuid, uuid.UUID)
                if vm.uuid == key:
                    return vm
            raise KeyError(key)

        raise KeyError(key)

    def __delitem__(self, key):
        vm = self[key]
        if isinstance(vm, qubes.vm.qubesvm.QubesVM) and not vm.is_halted():
            raise qubes.exc.QubesVMNotHaltedError(vm)
        self.app.fire_event("domain-pre-delete", pre_event=True, vm=vm)
        if isinstance(vm, qubes.vm.qubesvm.QubesVM):
            vm.libvirt_undefine()
        del self._dict[vm.qid]
        self.app.fire_event("domain-delete", vm=vm)
        if getattr(vm, "dispid", None):
            self._recent_dispids[getattr(vm, "dispid")] = int(time.monotonic())

    def __contains__(self, key):
        return any((key in (vm, vm.qid, vm.name, vm.uuid)) for vm in self)

    def __len__(self):
        return len(self._dict)

    def get_vms_based_on(self, template):
        template = self[template]
        return set(
            vm
            for vm in self
            if qubes.vm.qubesvm.get_active_template(vm) == template
        )

    def get_vms_connected_to(self, netvm):
        new_vms = {self[netvm]}
        dependent_vms = set()

        # Dependency resolving only makes sense on NetVM (or derivative)
        #       if not self[netvm_qid].is_netvm():
        #           return set([])

        while new_vms:
            cur_vm = new_vms.pop()
            for vm in cur_vm.connected_vms:
                if vm in dependent_vms:
                    continue
                dependent_vms.add(vm)
                #               if vm.is_netvm():
                new_vms.add(vm)

        return dependent_vms

    # XXX with Qubes Admin Api this will probably lead to race condition
    # whole process of creating and adding should be synchronised
    def get_new_unused_qid(self):
        used_ids = set(self.qids())
        for i in range(1, qubes.config.max_qid):
            if i not in used_ids:
                return i
        raise LookupError("Cannot find unused qid!")

    def get_new_unused_dispid(self):
        for _ in range(int(qubes.config.max_dispid**0.5)):
            dispid = random.SystemRandom().randrange(qubes.config.max_dispid)
            if not any(getattr(vm, "dispid", None) == dispid for vm in self):
                if dispid in self._recent_dispids:
                    delta_secs = (
                        int(time.monotonic()) - self._recent_dispids[dispid]
                    )
                    if delta_secs < self._no_dispid_reuse_period:
                        continue
                    del self._recent_dispids[dispid]
                    self.app.log.debug(
                        "Reused dispID {} after {} hours".format(
                            dispid, delta_secs / 60 / 60
                        )
                    )
                return dispid
        raise LookupError(
            ("https://xkcd.com/221/", "http://dilbert.com/strip/2001-10-25")[
                random.randint(0, 1)
            ]
        )


def _default_pool(app):
    """Default storage pool.

    1. If there is one named 'default', use it.
    2. Check if root fs is on LVM thin - use that
    3. Look for file(-reflink)-based pool pointing to /var/lib/qubes
    4. Fail
    """
    if "default" in app.pools:
        return app.pools["default"]

    if "DEFAULT_LVM_POOL" in os.environ:
        thin_pool = os.environ["DEFAULT_LVM_POOL"]
        for pool in app.pools.values():
            if pool.config.get("driver", None) != "lvm_thin":
                continue
            if pool.config["thin_pool"] == thin_pool:
                return pool
    # no DEFAULT_LVM_POOL, or pool not defined
    root_volume_group, root_thin_pool = (
        qubes.storage.DirectoryThinPool.thin_pool("/")
    )
    if root_thin_pool:
        for pool in app.pools.values():
            if pool.config.get("driver", None) != "lvm_thin":
                continue
            if (
                pool.config["volume_group"] == root_volume_group
                and pool.config["thin_pool"] == root_thin_pool
            ):
                return pool

    # not a thin volume? look for file pools
    for pool in app.pools.values():
        if pool.config.get("driver", None) not in ("file", "file-reflink"):
            continue
        if pool.config["dir_path"] == qubes.config.qubes_base_dir:
            return pool
    raise AttributeError("Cannot determine default storage pool")


def _setter_pool(app, prop, value):
    if isinstance(value, qubes.storage.Pool):
        return value
    try:
        return app.pools[value]
    except KeyError:
        raise qubes.exc.QubesPropertyValueError(
            app, prop, value, "No such storage pool"
        )


def _setter_default_netvm(app, prop, value):
    # skip netvm loop check while loading qubes.xml, to avoid tricky loading
    # order
    if not app.events_enabled:
        return value

    if value is None:
        return value
    # forbid setting to a value that would result in netvm loop
    for vm in app.domains:
        if not hasattr(vm, "netvm"):
            continue
        if not vm.property_is_default("netvm"):
            continue
        if value == vm or value in app.domains.get_vms_connected_to(vm):
            raise qubes.exc.QubesPropertyValueError(
                app, prop, value, "Network loop on '{!s}'".format(vm)
            )
    return value


def validate_kernel(obj, property_name: str, kernel: str) -> None:
    """Helper function to validate existence of specific kernel"""
    if not kernel:
        return
    dirname = os.path.join(
        qubes.config.qubes_base_dir,
        qubes.config.system_path["qubes_kernels_base_dir"],
        kernel,
    )
    if not os.path.exists(dirname):
        raise qubes.exc.QubesPropertyValueError(
            obj,
            obj.property_get_def(property_name),
            kernel,
            "Kernel {!r} not installed".format(kernel),
        )
    for filename in ("vmlinuz",):
        if not os.path.exists(os.path.join(dirname, filename)):
            raise qubes.exc.QubesPropertyValueError(
                obj,
                obj.property_get_def(property_name),
                kernel,
                "Kernel {!r} not properly installed: "
                "missing {!r} file".format(kernel, filename),
            )


def get_qube_prop_deps(
    qube,
    system_properties: list | None = None,
    qube_properties: list | None = None,
):
    if not system_properties:
        system_properties = []
    if not qube_properties:
        qube_properties = []
    system_deps: list = []
    qube_deps: list = []
    for obj in itertools.chain(qube.app.domains, (qube.app,)):
        if obj is qube:
            continue
        for prop in obj.property_list():
            if not (
                isinstance(prop, qubes.vm.VMProperty)
                and getattr(obj, prop.__name__, None) == qube
            ):
                continue
            if getattr(obj, "is_preload", False) and (
                prop.__name__ == "template"
                or (
                    prop.__name__ in ["default_dispvm", "management_dispvm"]
                    and getattr(obj, "template", None) == qube
                )
            ):
                continue
            if isinstance(obj, qubes.app.Qubes):
                if system_properties and prop.__name__ not in system_properties:
                    continue
                system_deps.append(prop.__name__)
            elif not obj.property_is_default(prop):
                if qube_properties and prop.__name__ not in qube_properties:
                    continue
                qube_deps.append((obj.name, prop.__name__))
    return system_deps, qube_deps


def _default_maxmem(self) -> int:
    """Get maximum memory available to the whole system in MiB."""
    return self.host.memory_total // 1024


def _default_no_cpus(self) -> int:
    return self.host.no_cpus


class Qubes(qubes.PropertyHolder):
    """Main Qubes application

    :param str store: path to ``qubes.xml``

    The store is loaded in stages:

    1.  In the first stage there are loaded some basic features from store
        (currently labels).

    2.  In the second stage stubs for all VMs are loaded. They are filled
        with their basic properties, like ``qid`` and ``name``.

    3.  In the third stage all global properties are loaded. They often
        reference VMs, like default netvm, so they should be filled after
        loading VMs.

    4.  In the fourth stage all remaining VM properties are loaded. They
        also need all VMs loaded, because they represent dependencies
        between VMs like aforementioned netvm.

    5.  In the fifth stage there are some fixups to ensure sane system
        operation.

    This class emits following events:

        .. event:: domain-add (subject, event, vm)

            When domain is added.

            :param subject: Event emitter
            :param event: Event name (``'domain-add'``)
            :param vm: Domain object

        .. event:: domain-pre-delete (subject, event, vm)

            When domain is deleted. VM still has reference to ``app`` object,
            and is contained within VMCollection. You may prevent removal by
            raising an exception.

            :param subject: Event emitter
            :param event: Event name (``'domain-pre-delete'``)
            :param vm: Domain object

        .. event:: domain-delete (subject, event, vm)

            When domain is deleted. VM still has reference to ``app`` object,
            but is not contained within VMCollection.

            :param subject: Event emitter
            :param event: Event name (``'domain-delete'``)
            :param vm: Domain object

        .. event:: pool-add (subject, event, pool)

            When storage pool is added.

            Handler for this event may be asynchronous.

            :param subject: Event emitter
            :param event: Event name (``'pool-add'``)
            :param pool: Pool object

        .. event:: pool-pre-delete (subject, event, pool)

            When pool is deleted. Pool is still contained within app.pools
            dictionary. You may prevent removal by raising an exception.

            Handler for this event may be asynchronous.

            :param subject: Event emitter
            :param event: Event name (``'pool-pre-delete'``)
            :param pool: Pool object

        .. event:: pool-delete (subject, event, pool)

            When storage pool is deleted. The pool is already removed at this
            point.

            Handler for this event may be asynchronous.

            :param subject: Event emitter
            :param event: Event name (``'pool-delete'``)
            :param pool: Pool object

        .. event:: qubes-close (subject, event)

            Fired when this Qubes() object instance is going to be closed
            and destroyed. In practice it is called only during tests, to
            cleanup objects from one test, before another.
            It is _not_ called when qubesd daemon is stopped.

            :param subject: Event emitter
            :param event: Event name (``'qubes-close'``)


    Methods and attributes:
    """

    default_guivm = qubes.VMProperty(
        "default_guivm",
        load_stage=3,
        default=lambda app: app.domains["dom0"],
        allow_none=True,
        doc="Default GuiVM for VMs.",
    )

    default_audiovm = qubes.VMProperty(
        "default_audiovm",
        load_stage=3,
        default=lambda app: app.domains["dom0"],
        allow_none=True,
        doc="Default AudioVM for VMs.",
    )

    default_netvm = qubes.VMProperty(
        "default_netvm",
        load_stage=3,
        default=None,
        allow_none=True,
        setter=_setter_default_netvm,
        doc="""Default NetVM for AppVMs. Initial state is `None`, which means
        that AppVMs are not connected to the Internet.""",
    )
    default_template = qubes.VMProperty(
        "default_template",
        load_stage=3,
        vmclass=qubes.vm.templatevm.TemplateVM,
        doc="Default template for new AppVMs",
        allow_none=True,
    )
    updatevm = qubes.VMProperty(
        "updatevm",
        load_stage=3,
        default=None,
        allow_none=True,
        doc="""Which VM to use as `yum` proxy for updating AdminVM and
        TemplateVMs""",
    )
    clockvm = qubes.VMProperty(
        "clockvm",
        load_stage=3,
        default=None,
        allow_none=True,
        doc="Which VM to use as NTP proxy for updating " "AdminVM",
    )
    default_kernel = qubes.property(
        "default_kernel",
        load_stage=3,
        doc="Which kernel to use when not overriden in VM",
    )
    default_dispvm = qubes.VMProperty(
        "default_dispvm",
        load_stage=3,
        default=None,
        setter=qubes.vm.setter_disposable_template,
        allow_none=True,
        doc="""Default disposable template to be used for spawning disposable
            qubes for service calls in this system.""",
    )

    management_dispvm = qubes.VMProperty(
        "management_dispvm",
        load_stage=3,
        default=None,
        allow_none=True,
        setter=qubes.vm.setter_disposable_template,
        doc="""Default disposable template to be used for spawning disposable
            qubes for managing a qube in this system.""",
    )

    default_pool = qubes.property(
        "default_pool",
        load_stage=3,
        default=_default_pool,
        setter=_setter_pool,
        doc="Default storage pool",
    )

    default_pool_private = qubes.property(
        "default_pool_private",
        load_stage=3,
        default=lambda app: app.default_pool,
        setter=_setter_pool,
        doc="Default storage pool for private volumes",
    )

    default_pool_root = qubes.property(
        "default_pool_root",
        load_stage=3,
        default=lambda app: app.default_pool,
        setter=_setter_pool,
        doc="Default storage pool for root volumes",
    )

    default_pool_volatile = qubes.property(
        "default_pool_volatile",
        load_stage=3,
        default=lambda app: app.default_pool,
        setter=_setter_pool,
        doc="Default storage pool for volatile volumes",
    )

    default_pool_kernel = qubes.property(
        "default_pool_kernel",
        load_stage=3,
        default=lambda app: app.default_pool,
        setter=_setter_pool,
        doc="Default storage pool for kernel volumes",
    )

    default_qrexec_timeout = qubes.property(
        "default_qrexec_timeout",
        load_stage=3,
        default=60,
        type=int,
        doc="""Default time in seconds after which qrexec connection attempt
        is deemed failed""",
    )

    default_shutdown_timeout = qubes.property(
        "default_shutdown_timeout",
        load_stage=3,
        default=60,
        type=int,
        doc="""Default time in seconds for VM shutdown to complete""",
    )

    default_allowed_reboots = qubes.property(
        "default_allowed_reboots",
        load_stage=3,
        type=int,
        setter=qubes.vm.qubesvm.setter_allowed_reboots,
        default=0,
        doc="Default setting for number of reboot requests that can be "
        "acknowledged",
    )

    stats_interval = qubes.property(
        "stats_interval",
        load_stage=3,
        default=3,
        type=int,
        doc="Interval in seconds for VM stats reporting (memory, CPU usage)",
    )

    # TODO #1637 #892
    check_updates_vm = qubes.property(
        "check_updates_vm",
        type=bool,
        setter=qubes.property.bool,
        load_stage=3,
        default=True,
        doc="Check for updates inside qubes. When False, new qubes are "
        "created with the service.qubes-update-check feature disabled",
    )

    maxmem = qubes.property(
        "maxmem",
        type=int,
        setter=qubes.property.forbidden,
        load_stage=3,
        default=_default_maxmem,
        doc="Maximum system memory.",
    )

    no_cpus = qubes.property(
        "no_cpus",
        type=int,
        setter=qubes.property.forbidden,
        load_stage=3,
        default=_default_no_cpus,
        doc="Quantity of CPUs",
    )

    @staticmethod
    def init_loop() -> None:
        """
        Helper to create loop and register asynchronous implementations to
        libvirt. You may call it as such:

        >>> import qubes
        >>> qubes.Qubes.init_loop()
        >>> app = qubes.Qubes()
        """
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop=loop)
        libvirtaio.virEventRegisterAsyncIOImpl(loop=loop)

    def __init__(
        self, store=None, load=True, offline_mode=None, lock=False, **kwargs
    ):
        #: logger instance for logging global messages
        self.log = logging.getLogger("app")
        self.log.debug("init() -> %#x", id(self))
        self.log.debug("stack:")
        for frame in traceback.extract_stack():
            self.log.debug("%s", frame)

        self._extensions = qubes.ext.get_extensions()

        #: collection of all VMs managed by this Qubes instance
        self.domains = VMCollection(self)

        #: collection of all available labels for VMs
        self.labels = {}

        #: collection of all pools
        self.pools = {}

        if store is not None:
            self._store = store
        else:
            self._store = os.environ.get(
                "QUBES_XML_PATH",
                os.path.join(
                    qubes.config.qubes_base_dir,
                    qubes.config.system_path["qubes_store_filename"],
                ),
            )

        super().__init__(xml=None, **kwargs)

        self.__load_timestamp = None
        self.__locked_fh = None
        self._domain_event_callback_id = None

        #: jinja2 environment for libvirt XML templates
        self.env = jinja2.Environment(
            loader=jinja2.FileSystemLoader(
                [
                    "/etc/qubes/templates",
                    "/usr/share/qubes/templates",
                ]
            ),
            undefined=jinja2.StrictUndefined,
            autoescape=True,
        )

        #: Connection to VMM
        reconnect_cb = None
        disconnect_cb = None
        if not offline_mode:
            reconnect_cb = self.register_event_handlers
            disconnect_cb = self.deregister_event_handlers
        self.vmm = VMMConnection(
            offline_mode=offline_mode,
            libvirt_reconnect_cb=reconnect_cb,
            libvirt_disconnect_cb=disconnect_cb,
        )

        #: Information about host system
        self.host = QubesHost(self)

        if load:
            self.load(lock=lock)

        self.events_enabled = True
        if callable(reconnect_cb):
            reconnect_cb()

    @property
    def store(self):
        return self._store

    def _migrate_global_properties(self):
        """Migrate renamed/dropped properties or properties that had weak or no
        setter to a stricter setter, that would make current value invalid,
        requiring setting it to None, to avoid failure to load XML and qubesd.
        """
        if self.xml is None:
            return

        # Drop invalid setting.
        for prop in ["default_dispvm", "management_dispvm"]:
            for obj in [self] + list(self.domains):
                if obj.xml is None:
                    continue
                node_dispvm = obj.xml.find(
                    f"./properties/property[@name='{prop}']"
                )
                if node_dispvm is None or node_dispvm.text is None:
                    continue
                dispvm = self.domains[node_dispvm.text]
                if getattr(dispvm, "template_for_dispvms", None):
                    continue
                node_dispvm.text = ""

    def _migrate_labels(self):
        """Migrate changed labels"""
        if self.xml is None:
            return

        # fix grey being green
        grey_label = self.xml.find("./labels/label[@color='0x555753']")
        if grey_label is not None:
            grey_label.set("color", "0x555555")

    def load(self, lock=False):
        """Open qubes.xml

        :throws EnvironmentError: failure on parsing store
        :throws xml.parsers.expat.ExpatError: failure on parsing store
        :raises: ``lxml.etree.XMLSyntaxError`` on syntax error in qubes.xml
        """

        fh = self._acquire_lock()
        self.xml = lxml.etree.parse(fh)

        self._migrate_labels()

        # stage 1: load labels and pools
        for node in self.xml.xpath("./labels/label"):
            label = qubes.Label.fromxml(node)
            self.labels[label.index] = label

        for node in self.xml.xpath("./pools/pool"):
            name = node.get("name")
            assert name, "Pool name '%s' is invalid " % name
            try:
                self.pools[name] = self._get_pool(**node.attrib)
            except qubes.exc.QubesException as e:
                self.log.error(str(e))

        # stage 2: load VMs
        for node in self.xml.xpath("./domains/domain"):
            # pylint: disable=no-member
            cls = self.get_vm_class(node.get("class"))
            vm = cls(self, node)
            vm.load_properties(load_stage=2)
            vm.init_log()
            self.domains.add(vm, _enable_events=False)

        if 0 not in self.domains:
            self.domains.add(
                qubes.vm.adminvm.AdminVM(self, None), _enable_events=False
            )

        self._migrate_global_properties()

        # stage 3: load global properties
        self.load_properties(load_stage=3)

        # stage 4: fill all remaining VM properties
        for vm in self.domains:
            vm.load_properties(load_stage=4)
            vm.load_extras()

        # stage 5: misc fixups

        self.property_require("default_guivm", allow_none=True)
        self.property_require("default_netvm", allow_none=True)
        self.property_require("default_template", allow_none=True)
        self.property_require("clockvm", allow_none=True)
        self.property_require("updatevm", allow_none=True)

        for vm in self.domains:
            vm.events_enabled = True
            vm.fire_event("domain-load")
            if isinstance(vm, qubes.vm.qubesvm.QubesVM):
                vm.libvirt_define()

        # get a file timestamp (before closing it - still holding the lock!),
        # to detect whether anyone else has modified it in the meantime
        self.__load_timestamp = os.path.getmtime(self._store)

        if not lock:
            self._release_lock()

    def __xml__(self):
        element = lxml.etree.Element("qubes")

        element.append(self.xml_labels())

        pools_xml = lxml.etree.Element("pools")
        for pool in self.pools.values():
            xml = pool.__xml__()
            if xml is not None:
                pools_xml.append(xml)

        element.append(pools_xml)

        element.append(self.xml_properties())

        domains = lxml.etree.Element("domains")
        for vm in self.domains:
            domains.append(vm.__xml__())
        element.append(domains)

        return element

    def __str__(self):
        return type(self).__name__

    def save(self, lock=True, log_level=logging.DEBUG):
        """Save all data to qubes.xml

        There are several problems with saving :file:`qubes.xml` which must be
        mitigated:

        - Running out of disk space. No space left should not result in empty
          file. This is done by writing to temporary file and then renaming.
        - Attempts to write two or more files concurrently. This is done by
          sophisticated locking.

        :param bool lock: keep file locked after saving
        :throws EnvironmentError: failure on saving
        """

        if not self.__locked_fh:
            self._acquire_lock(for_save=True)

        with qubes.utils.replace_file(
            self._store,
            permissions=0o660,
            close_on_success=False,
            logger=self.log,
            log_level=log_level,
        ) as fh_new:
            lxml.etree.ElementTree(self.__xml__()).write(
                fh_new, encoding="utf-8", pretty_print=True
            )
            with suppress(KeyError):  # group not found
                os.fchown(fh_new.fileno(), -1, grp.getgrnam("qubes").gr_gid)

        # update stored mtime, in case of multiple save() calls without
        # loading qubes.xml again
        self.__load_timestamp = os.path.getmtime(self._store)

        # this releases lock for all other processes,
        # but they should instantly block on the new descriptor
        self.__locked_fh.close()
        self.__locked_fh = fh_new

        if not lock:
            self._release_lock()

    def close(self):
        """Deconstruct the object and break circular references

        After calling this the object is unusable, not even for saving."""

        self.log.debug("close() <- %#x", id(self))
        for frame in traceback.extract_stack():
            self.log.debug("%s", frame)

        # let all the extension cleanup things
        self.fire_event("qubes-close")

        super().close()

        # Only our Lord, The God Almighty, knows what references
        # are kept in extensions.
        # NOTE: this doesn't really delete extension objects - Extension class
        # saves reference to instance, and also various registered (class level)
        # event handlers do that too
        del self._extensions

        for vm in self.domains:
            vm.close()
        self.domains.close()
        del self.domains

        self.vmm.close()
        del self.vmm

        del self.host

        if self.__locked_fh:
            self._release_lock()

    def _acquire_lock(self, for_save=False):
        assert self.__locked_fh is None, "double lock"

        while True:
            try:
                fd = os.open(
                    self._store, os.O_RDWR | (os.O_CREAT * int(for_save))
                )
            except FileNotFoundError:
                if not for_save:
                    raise qubes.exc.QubesException(
                        "Qubes XML store {!r} is missing; "
                        "use qubes-create tool".format(self._store)
                    )
                raise

            # While we were waiting for lock, someone could have unlink()ed
            # (or rename()d) our file out of the filesystem. We have to
            # ensure we got lock on something linked to filesystem.
            # If not, try again.
            if os.fstat(fd) != os.stat(self._store):
                os.close(fd)
                continue

            if (
                self.__load_timestamp
                and os.path.getmtime(self._store) != self.__load_timestamp
            ):
                os.close(fd)
                raise qubes.exc.QubesException(
                    "Someone else modified qubes.xml in the meantime"
                )

            break

        fcntl.lockf(fd, fcntl.LOCK_EX)

        self.__locked_fh = os.fdopen(fd, "r+b")
        return self.__locked_fh

    def _release_lock(self):
        assert self.__locked_fh is not None, "double release"

        # intentionally do not call explicit unlock to not unlock the file
        # before all buffers are flushed
        self.__locked_fh.close()
        self.__locked_fh = None

    def load_initial_values(self):
        self.labels = {
            1: qubes.Label(1, "0xcc0000", "red"),
            2: qubes.Label(2, "0xf57900", "orange"),
            3: qubes.Label(3, "0xedd400", "yellow"),
            4: qubes.Label(4, "0x73d216", "green"),
            5: qubes.Label(5, "0x555555", "gray"),
            6: qubes.Label(6, "0x3465a4", "blue"),
            7: qubes.Label(7, "0x75507b", "purple"),
            8: qubes.Label(8, "0x000000", "black"),
        }
        assert max(self.labels.keys()) == qubes.config.max_default_label

        pool_configs = copy.deepcopy(qubes.config.defaults["pool_configs"])

        for name, config in pool_configs.items():
            if "driver" not in config and "dir_path" in config:
                config["driver"] = "file"
                try:
                    os.makedirs(config["dir_path"], exist_ok=True)
                    if qubes.storage.reflink.is_supported(config["dir_path"]):
                        config["driver"] = "file-reflink"
                        config["setup_check"] = False  # don't check twice
                except PermissionError:  # looks like a testing environment
                    pass  # stay with 'file'
            self.pools[name] = self._get_pool(**config)

        self.default_pool_kernel = "linux-kernel"

        self.domains.add(qubes.vm.adminvm.AdminVM(self, None, label="black"))

    @classmethod
    def create_empty_store(cls, *args, **kwargs):
        self = cls(*args, load=False, **kwargs)
        if os.path.exists(self.store):
            raise qubes.exc.QubesException(
                "{} already exists, aborting".format(self.store)
            )
        self.load_initial_values()
        # TODO py3 get lock= as keyword-only arg
        self.save(kwargs.get("lock"))

        return self

    def xml_labels(self):
        """Serialise labels

        :rtype: ``lxml.etree._Element``
        """

        labels = lxml.etree.Element("labels")
        for label in sorted(self.labels.values(), key=lambda labl: labl.index):
            labels.append(label.__xml__())
        return labels

    @staticmethod
    def get_vm_class(clsname):
        """Find the class for a domain.

        Classes are registered as setuptools' entry points in ``qubes.vm``
        group. Any package may supply their own classes.

        :param str clsname: name of the class
        :return type: class
        """

        try:
            return qubes.utils.get_entry_point_one(
                qubes.vm.VM_ENTRY_POINT, clsname
            )
        except KeyError:
            raise qubes.exc.QubesException(
                "no such VM class: {!r}".format(clsname)
            )
        # don't catch TypeError

    def add_new_vm(self, cls, qid=None, **kwargs):
        """Add new Virtual Machine to collection"""

        if qid is None:
            qid = self.domains.get_new_unused_qid()

        if isinstance(cls, str):
            cls = self.get_vm_class(cls)
        # handle default template; specifically allow template=None (do not
        # override it with default template)
        if "template" not in kwargs and hasattr(cls, "template"):
            if cls == self.get_vm_class("DispVM"):
                kwargs["template"] = self.default_dispvm
            else:
                kwargs["template"] = self.default_template
            if kwargs["template"] is None:
                raise qubes.exc.QubesValueError(
                    "Template for the qube not specified, nor default "
                    "template set."
                )
        elif "template" in kwargs and isinstance(kwargs["template"], str):
            kwargs["template"] = self.domains[kwargs["template"]]

        return self.domains.add(cls(self, None, qid=qid, **kwargs))

    def get_label(self, label):
        """Get label as identified by index or name

        :throws KeyError: when label is not found
        """

        # first search for index, verbatim
        with suppress(KeyError):
            return self.labels[label]

        # then search for name
        for i in self.labels.values():
            if i.name == label:
                return i

        # last call, if label is a number represented as str, search in indices
        with suppress(KeyError, ValueError):
            return self.labels[int(label)]

        raise qubes.exc.QubesLabelNotFoundError(label)

    async def setup_pools(self):
        """Run implementation specific setup for each storage pool."""
        await qubes.utils.void_coros_maybe(
            pool.setup() for pool in self.pools.values()
        )

    async def add_pool(self, name, **kwargs):
        """Add a storage pool to config."""

        if name in self.pools:
            raise qubes.exc.QubesException(
                "pool named %s already exists \n" % name
            )

        kwargs["name"] = name
        pool = self._get_pool(**kwargs)
        await qubes.utils.coro_maybe(pool.setup())
        self.pools[name] = pool
        await self.fire_event_async("pool-add", pool=pool)
        return pool

    async def remove_pool(self, name):
        """Remove a storage pool from config file."""
        try:
            pool = self.pools[name]
            volumes = [
                (vm, volume)
                for vm in self.domains
                if isinstance(vm, qubes.vm.LocalVM)
                for volume in vm.volumes.values()
                if volume.pool is pool
            ]
            if volumes:
                raise qubes.exc.QubesPoolInUseError(pool)
            prop_suffixes = ["", "_kernel", "_private", "_root", "_volatile"]
            for suffix in prop_suffixes:
                if getattr(self, "default_pool" + suffix, None) is pool:
                    raise qubes.exc.QubesPoolInUseError(
                        pool,
                        "Storage pool is in use: "
                        "set as {}".format("default_pool" + suffix),
                    )
            await self.fire_event_async(
                "pool-pre-delete", pre_event=True, pool=pool
            )
            del self.pools[name]
            await self.fire_event_async("pool-delete", pool=pool)
        except KeyError:
            pass

    def get_pool(self, pool):
        """Returns a :py:class:`qubes.storage.Pool` instance"""
        if isinstance(pool, qubes.storage.Pool):
            return pool
        try:
            return self.pools[pool]
        except KeyError:
            raise qubes.exc.QubesException("Unknown storage pool " + pool)

    @staticmethod
    def _get_pool(**kwargs):
        try:
            name = kwargs["name"]
            assert name, "Name needs to be an non empty string"
        except KeyError:
            raise qubes.exc.QubesException("No pool name for pool")

        try:
            driver = kwargs["driver"]
        except KeyError:
            raise qubes.exc.QubesException(
                "No driver specified for pool " + name
            )
        try:
            klass = qubes.utils.get_entry_point_one(
                qubes.storage.STORAGE_ENTRY_POINT, driver
            )
            del kwargs["driver"]
            return klass(**kwargs)

        except KeyError:
            raise qubes.exc.QubesException(
                "No driver %s for pool %s" % (driver, name)
            )

    async def stop_storage(self):
        """
        Stop the storage of all domains that are not running.
        """

        async def stop(i):
            async with i.startup_lock:
                if not i.is_running():
                    await i.storage.stop()

        future = tuple(
            asyncio.create_task(stop(i))
            for i in self.domains
            if i.klass != "AdminVM"
        )
        finished = ()
        while future:
            qubes.utils.systemd_extend_timeout()
            finished, future = await asyncio.wait(future, timeout=30)
            for i in finished:
                try:
                    await i
                except Exception:  # pylint: disable=broad-except
                    self.log.exception(
                        "Stopping storage for a qube raised an exception"
                    )

    def init_power_state(self):
        """
        Sets initial power state of each domain during qubesd startup, in order
        to avoid:

        - Querying the state of each domain, which is slow
        - Sending extraneous events on ``libvirt_reconnect``, which can cause
          problems on events that shouldn't be fired multiple times
        """
        seen = {}
        if self.vmm.is_xen:
            info = self.vmm.xc.domain_getinfo(0, 1024)
            for domain in info:
                power_state = None
                is_running = None
                name = self.get_name_from_domid(domain["domid"])
                if not name or name.endswith("-dm"):
                    continue
                if name == "Domain-0":
                    name = "dom0"
                qube = self.domains[name]
                if not isinstance(qube, qubes.vm.qubesvm.QubesVM):
                    continue
                if domain["dying"]:
                    is_running = False
                    power_state = "Halted"
                elif domain["crashed"]:
                    is_running = False
                    power_state = "Crashed"
                elif domain["blocked"] or domain["running"]:
                    is_running = True
                    power_state = "Running"
                elif domain["paused"]:
                    is_running = True
                    power_state = "Paused"
                elif domain["shutdown"] and domain["shutdown_reason"] == 2:
                    # SHUTDOWN_suspend
                    # https://github.com/xen-project/xen/blob/f0afc445e94540f0ebc60905225b11b28da822c6/xen/include/public/sched.h#L158-L162
                    is_running = True
                    power_state = "Suspended"
                if is_running is not None:
                    seen[qube] = {
                        "is_running": is_running,
                        "power_state": power_state,
                    }
        else:
            inactive = self.vmm.libvirt_conn.listAllDomains(
                libvirt.VIR_CONNECT_GET_ALL_DOMAINS_STATS_INACTIVE
            )
            active = self.vmm.libvirt_conn.listAllDomains(
                libvirt.VIR_CONNECT_GET_ALL_DOMAINS_STATS_ACTIVE
            )
            running = self.vmm.libvirt_conn.listAllDomains(
                libvirt.VIR_CONNECT_GET_ALL_DOMAINS_STATS_RUNNING
            )
            paused = self.vmm.libvirt_conn.listAllDomains(
                libvirt.VIR_CONNECT_GET_ALL_DOMAINS_STATS_PAUSED
            )
            other = self.vmm.libvirt_conn.listAllDomains(
                libvirt.VIR_CONNECT_GET_ALL_DOMAINS_STATS_OTHER
            )
            for domain in inactive:
                qube = self.domains[domain.name()]
                if not isinstance(qube, qubes.vm.qubesvm.QubesVM):
                    continue
                seen[qube] = {
                    "is_running": False,
                    "power_state": "Halted",
                }
            for domain in active:
                power_state = None
                is_running = None
                if name == "Domain-0":
                    name = "dom0"
                qube = self.domains[domain.name()]
                if not isinstance(qube, qubes.vm.qubesvm.QubesVM):
                    continue
                is_running = True
                if domain in running:
                    power_state = "Running"
                elif domain in paused:
                    power_state = "Paused"
                elif (
                    domain in other
                    and domain.state()[0] == libvirt.VIR_DOMAIN_PMSUSPENDED
                ):
                    power_state = "Suspended"
                if is_running is not None:
                    seen[qube] = {
                        "is_running": is_running,
                        "power_state": power_state,
                    }
        for qube in self.domains:
            if qube in seen:
                continue
            if not isinstance(qube, qubes.vm.qubesvm.QubesVM):
                continue
            qube.log.info("Qube not found in VMM, power state set to Halted")
            seen[qube] = {
                "is_running": False,
                "power_state": "Halted",
            }
        for qube, props in seen.items():
            qube.init_power_state(
                is_running=props["is_running"],
                power_state=props["power_state"],
            )

    def register_event_handlers(self, old_connection=None):
        """Register libvirt event handlers, which will translate libvirt
        events into qubes.events. This function should be called only in
        'qubesd' process and only when mainloop has been already set.
        """
        self.log.info("Registering events to new libvirt connection")
        conn = old_connection or self.vmm.libvirt_conn
        self._domain_event_callback_id = conn.domainEventRegisterAny(
            None,  # any domain
            libvirt.VIR_DOMAIN_EVENT_ID_LIFECYCLE,
            self._domain_event_callback,
            None,
        )
        # On libvirt reconnection, ensure power events aren't missed.
        if old_connection:
            for vm in self.domains.values():
                if isinstance(vm, qubes.vm.qubesvm.QubesVM):
                    vm.libvirt_reconnect()
        else:
            self.init_power_state()

    def deregister_event_handlers(self, old_connection):
        """
        Deregister libvirt event handlers and cached properties when connection
        is closed.
        """
        self.log.info(
            "Deregistering events and cached properties from old libvirt "
            "connection"
        )
        if self._domain_event_callback_id is not None:
            with suppress(libvirt.libvirtError):
                old_connection.domainEventDeregisterAny(
                    self._domain_event_callback_id
                )
            self._domain_event_callback_id = None
        # On libvirt disconnection, discard cached power state to force queries
        # to the power state to go through VirDomainWrapper, and at least
        # attempt to reconnect. But if domains attribute is missing, we are
        # closing the app, so it is safe to ignore it.
        if hasattr(self, "domains"):
            for vm in self.domains.values():
                if isinstance(vm, qubes.vm.qubesvm.QubesVM):
                    vm.libvirt_disconnect()

    def _domain_event_callback(self, _conn, domain, event, detail, _opaque):
        """Generic libvirt event handler (virConnectDomainEventCallback),
        translate libvirt event into qubes.events.
        """
        if not self.events_enabled:
            return

        try:
            vm = self.domains[domain.name()]
        except KeyError:
            # ignore events for unknown domains
            return
        vm.on_libvirt_domain_lifecycle(event=event, detail=detail)

    @qubes.events.handler("domain-pre-delete")
    def on_domain_pre_deleted(self, event, vm):
        """
        Forbid deleting qube if it is a dependency of another qube.

        :param str event: Event which was fired.
        :param qubes.vm.qubesvm.QubesVM vm: Qube name.
        """
        # pylint: disable=unused-argument
        dependencies = []
        system_deps, qube_deps = get_qube_prop_deps(qube=vm)
        if system_deps:
            dependencies = [("@GLOBAL", dep) for dep in system_deps]
        if qube_deps:
            dependencies.extend(qube_deps)
        if dependencies:
            self.log.error(
                "Cannot remove %s as it is used by %s",
                vm,
                ", ".join(
                    ":".join(str(i) for i in tup) for tup in dependencies
                ),
            )
            raise qubes.exc.QubesVMInUseError(
                vm,
                "Domain is in use: {!r};  see 'journalctl -u qubesd -e' in dom0"
                " for details".format(vm.name),
            )
        if isinstance(vm, qubes.vm.qubesvm.QubesVM):
            assignments = vm.get_provided_assignments()
        else:
            assignments = []
        if assignments:
            desc = ", ".join(assignment.port_id for assignment in assignments)
            raise qubes.exc.QubesVMInUseError(
                vm, "VM has devices assigned to other VMs: " + desc
            )

    @qubes.events.handler("domain-delete")
    def on_domain_deleted(self, event, vm):
        # pylint: disable=unused-argument
        for propname in (
            "default_guivm",
            "default_netvm",
            "clockvm",
            "updatevm",
            "default_template",
        ):
            with suppress(AttributeError):
                if getattr(self, propname) == vm:
                    delattr(self, propname)

    @qubes.events.handler("property-pre-set:clockvm")
    def on_property_pre_set_clockvm(self, event, name, newvalue, oldvalue=None):
        # pylint: disable=unused-argument
        if newvalue is None:
            return
        if "service.clocksync" not in newvalue.features:
            newvalue.features["service.clocksync"] = True

    @qubes.events.handler("property-set:clockvm", "property-reset:clockvm")
    def on_property_set_clockvm(
        self, event, name, newvalue=None, oldvalue=None
    ):
        # pylint: disable=unused-argument
        # on reset, newvalue is not given: the default is None
        if oldvalue == newvalue:
            return
        if oldvalue and oldvalue.features.get("service.clocksync", False):
            del oldvalue.features["service.clocksync"]

    @qubes.events.handler(
        "property-pre-set:default_netvm", "property-pre-reset:default_netvm"
    )
    def on_property_pre_set_default_netvm(
        self, event, name, newvalue=None, oldvalue=None
    ):
        # pylint: disable=unused-argument,invalid-name
        # on reset, newvalue is not given: the default is None
        for vm in self.domains:
            if hasattr(vm, "netvm") and vm.property_is_default("netvm"):
                # Use pre-set event instead of pre-reset, so it can get both
                # old and new values, and perform necessary actions.
                # Especially, it needs to detach old netvm.
                vm.fire_event(
                    "property-pre-set:netvm",
                    pre_event=True,
                    name="netvm",
                    newvalue=newvalue,
                    oldvalue=oldvalue,
                )

    @qubes.events.handler(
        "property-set:default_netvm", "property-reset:default_netvm"
    )
    def on_property_set_default_netvm(
        self, event, name, newvalue=None, oldvalue=None
    ):
        # pylint: disable=unused-argument
        for vm in self.domains:
            if hasattr(vm, "netvm") and vm.property_is_default("netvm"):
                # fire property-reset:netvm as it is responsible for resetting
                # netvm to its default value
                vm.fire_event(
                    "property-reset:netvm", name="netvm", oldvalue=oldvalue
                )

    @qubes.events.handler(
        "property-set:default_allowed_reboots",
        "property-reset:default_allowed_reboots",
    )
    def on_property_set_default_allowed_reboots(
        self, event, name, newvalue=None, oldvalue=None
    ):
        # pylint: disable=unused-argument
        for vm in self.domains:
            if hasattr(vm, "allowed_reboots") and vm.property_is_default(
                "allowed_reboots"
            ):
                vm.fire_event(
                    "property-reset:allowed_reboots",
                    name="netvm",
                    oldvalue=oldvalue,
                )

    @qubes.events.handler(
        "property-set:default_dispvm",
        "property-reset:default_dispvm",
    )
    def on_property_set_default_dispvm(
        self, event, name, newvalue=None, oldvalue=None
    ):
        """
        When system's default_dispvm is (re)set, alert every domain that has
        the default value.

        If there is a difference between the maximum number of preloaded
        disposables configured globally and on the new and old setting, adapt
        it to match the current scenario.

        :param str event: Event which was fired.
        :param str name: Property name.
        :param qubes.vm.mix.dvmtemplate.DVMTemplateMixin newvalue: New value \
            of the property.
        :param qubes.vm.mix.dvmtemplate.DVMTemplateMixin oldvalue: Old value \
            of the property.
        """
        # pylint: disable=unused-argument
        for vm in self.domains:
            if hasattr(vm, "default_dispvm") and vm.property_is_default(
                "default_dispvm"
            ):
                # fire property-reset:default_dispvm as it is responsible for
                # resetting dispvm to its default value
                vm.fire_event(
                    "property-reset:default_dispvm",
                    name="default_dispvm",
                    oldvalue=oldvalue,
                )

        if not newvalue:
            newvalue = self.default_dispvm
        if newvalue == oldvalue:
            return
        old_appvm = None
        appvm = None
        if oldvalue:
            old_appvm = self.domains[oldvalue]
        if newvalue:
            appvm = self.domains[newvalue]
        if (
            old_appvm
            and old_appvm.get_feat_global_preload_max() is not None
            and old_appvm.is_global_preload_distinct()
        ):
            reason = "it was the default_dispvm"
            asyncio.ensure_future(
                old_appvm.fire_event_async(
                    "domain-preload-dispvm-start", reason=reason
                )
            )
        if (
            appvm
            and appvm.get_feat_global_preload_max() is not None
            and appvm.is_global_preload_distinct()
        ):
            reason = "it became the default_dispvm"
            asyncio.ensure_future(
                appvm.fire_event_async(
                    "domain-preload-dispvm-start", reason=reason
                )
            )

    @qubes.events.handler("property-pre-set:default_kernel")
    # pylint: disable-next=invalid-name
    def on_property_pre_set_default_kernel(
        self, event, name, newvalue, oldvalue=None
    ):
        # pylint: disable=unused-argument
        validate_kernel(self, "default_kernel", newvalue)

    @qubes.events.handler("property-pre-reset:default_kernel")
    # pylint: disable-next=invalid-name
    def on_property_pre_reset_default_kernel(self, event, name, oldvalue=None):
        """Forbid unsetting default_kernel, it has no default value"""
        # pylint: disable=unused-argument
        raise qubes.exc.QubesValueError(
            "Cannot unset default_kernel, it has no default value. "
            "Set it to an installed kernel instead, or to an empty value "
            "to make qubes use their own kernel"
        )

    def get_name_from_domid(self, domid) -> str | None:
        """
        Get qube that has a domid controlled by the VMM.

        The ``domid`` is not the same as ``QubesVM.qid``, it is the same as
        ``QubesVM.xid``, which is ``QubesVM.libvirt_domain.ID()``.

        Implementation specific methods are used so internal domains can be
        shown, in case of Xen, it is able to query device model stub domains.

        Returns the domain name.
        """
        if self.vmm.is_xen:
            name = self.vmm.xs.read("", "/local/domain/{}/name".format(domid))
            if name is None:
                return None
            name = name.decode()
        else:
            name = self.vmm.libvirt_conn.lookupByID(domid).name()
        return name
