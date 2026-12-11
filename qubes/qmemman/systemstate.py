#
# The Qubes OS Project, https://www.qubes-os.org/
#
# Copyright (C) 2010  Rafal Wojtczuk  <rafal@invisiblethingslab.com>
# Copyright (C) 2013 Marek Marczykowski-Górecki
#                           <marmarek@invisiblethingslab.com>
#
# This library is free software; you can redistribute it and/or
# modify it under the terms of the GNU General Public
# License as published by the Free Software Foundation; either
# version 2 of the License, or (at your option) any later version.
#
# This library is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU
# Lesser General Public License for more details.
#
# You should have received a copy of the GNU General Public
# License along with this library; if not, see <https://www.gnu.org/licenses/>.

import functools
import logging
import os
import time
import xen.lowlevel  # pylint: disable=import-error
from pathlib import Path
from typing import Optional

import qubes.qmemman
import qubes.qmemman.algo
from qubes.qmemman.domainstate import DomainState

BALLOON_DELAY = 0.1
XEN_FREE_MEM_LEFT = 50 * 1024 * 1024
XEN_FREE_MEM_MIN = 25 * 1024 * 1024
# Overhead of per-page Xen structures, taken from OpenStack
# nova/virt/xenapi/driver.py
# see https://wiki.openstack.org/wiki/XenServer/Overhead
MEM_OVERHEAD_FACTOR = 1.0 / 1.00781
CHECK_PERIOD_S = 3
CHECK_MB_S = 100
MIN_TOTAL_MEMORY_TRANSFER = 150 * 1024 * 1024
MIN_MEM_CHANGE_WHEN_UNDER_PREF = 15 * 1024 * 1024
#: minimum time between two balances that only redistribute surplus memory,
#: see :py:meth:`SystemState.postpone_balance`
MIN_SURPLUS_BALANCE_INTERVAL_S = 5
#: do not postpone a balance when the used memory of some domain grew by more
#: than this since the last balance
MAX_GROWTH_WITHOUT_BALANCE = 300 * 1024 * 1024
#: number of loop iterations for CHECK_PERIOD_S seconds
CHECK_PERIOD = max(1, int((CHECK_PERIOD_S + 0.0) / BALLOON_DELAY))
#: number of free memory bytes expected to get during CHECK_PERIOD_S
#: seconds
CHECK_DELTA = CHECK_PERIOD_S * CHECK_MB_S * 1024 * 1024
LAST_SECOND = max(1, int(1 / BALLOON_DELAY))


class SystemState:
    def __init__(self) -> None:
        self.log = logging.getLogger("qmemman.systemstate")
        self.log.debug("SystemState()")

        self.dom_dict: dict[str, DomainState] = {}
        self.xc: xen.lowlevel.xc.xc = None
        self.xs: xen.lowlevel.xs.xs = None
        self.all_phys_mem: int = 0
        #: time.monotonic() of the last balance that set memory targets
        self.last_balance_time: Optional[float] = None
        #: time.monotonic() when a postponed balance is due, or None
        self.deferred_balance_time: Optional[float] = None
        #: used memory of each domain at the last balance
        self.last_balance_used: dict[str, int] = {}
        #: maximum memory of each domain at the last balance
        self.last_balance_max: dict[str, int] = {}
        #: last value written to qubes.config.qmemman_avail_mem_file
        self.last_avail_mem: Optional[int] = None

    def init(self) -> None:
        self.xc = xen.lowlevel.xc.xc()
        self.xs = xen.lowlevel.xs.xs()
        # We divide total and free physical memory by this to get "assignable"
        # memory
        try:
            self.all_phys_mem = int(
                self.xc.physinfo()["total_memory"] * 1024 * MEM_OVERHEAD_FACTOR
            )
        except xen.lowlevel.xc.Error:
            pass

    def get_xs_path(self, domid, key) -> str:
        return "/local/domain/" + str(domid) + "/memory/" + key

    def add_domain(self, domid) -> None:
        self.log.debug("add_domain(domid={!r})".format(domid))
        self.dom_dict[domid] = DomainState(domid)
        # TODO: move to DomainState.__init__
        target_str = self.xs.read("", self.get_xs_path(domid, "target"))
        if target_str:
            self.dom_dict[domid].last_target = int(target_str) * 1024

    def del_domain(self, domid) -> None:
        self.log.debug("del_domain(domid={!r})".format(domid))
        self.dom_dict.pop(domid)
        self.last_balance_used.pop(domid, None)
        self.last_balance_max.pop(domid, None)

    def has_unknown_domains(self) -> bool:
        """Does Xen run a domain that was not added with add_domain()?"""
        return any(
            str(domain["domid"]) not in self.dom_dict
            for domain in self.xc.domain_getinfo()
            if not domain["dying"]
        )

    def get_free_xen_mem(self) -> int:
        xen_free = int(
            self.xc.physinfo()["free_memory"] * 1024 * MEM_OVERHEAD_FACTOR
        )
        # Check for domains which have assigned more memory than really used -
        # do not count it as "free", because domain is free to use it at any
        # time. Assumption: self.refresh_mem_actual was called before (so
        # dom.mem_actual is up-to-date)
        assigned_but_unused = functools.reduce(
            lambda acc, dom: acc + max(0, dom.last_target - dom.mem_current),
            self.dom_dict.values(),
            0,
        )
        # If, at any time, Xen have less memory than XEN_FREE_MEM_MIN, it is a
        # failure of qmemman. Collect as much data as possible to debug it
        if xen_free < XEN_FREE_MEM_MIN:
            self.log.error(
                "Xen free = {!r} below acceptable value! "
                "assigned_but_unused={!r}, dom_dict={!r}".format(
                    xen_free, assigned_but_unused, self.dom_dict
                )
            )
        elif xen_free < assigned_but_unused + XEN_FREE_MEM_MIN:
            self.log.error(
                "Xen free = {!r} too small to satisfy assignments! "
                "assigned_but_unused={!r}, dom_dict={!r}".format(
                    xen_free, assigned_but_unused, self.dom_dict
                )
            )
        return xen_free - assigned_but_unused

    # Refresh information on memory assigned to all or specific domains
    def refresh_mem_actual(self, domid_list: Optional[list] = None) -> None:
        for domain in self.xc.domain_getinfo():
            domid = str(domain["domid"])
            paused = bool(domain["paused"])
            if domid not in self.dom_dict:
                continue
            if domid_list and domid not in domid_list:
                continue
            dom = self.dom_dict[domid]
            dom.paused = paused
            if dom.paused:
                dom.no_progress = True
            # Real memory usage
            dom.mem_current = domain["mem_kb"] * 1024
            # What VM is using or can use
            dom.mem_actual = max(
                dom.mem_current,
                dom.last_target,
            )
            hotplug_max = self.xs.read(
                "", self.get_xs_path(domid, "hotplug-max")
            )
            static_max = self.xs.read("", self.get_xs_path(domid, "static-max"))
            if hotplug_max:
                dom.mem_max = int(hotplug_max) * 1024
                dom.use_hotplug = True
            elif static_max:
                dom.mem_max = int(static_max) * 1024
                dom.use_hotplug = False
            else:
                dom.mem_max = self.all_phys_mem
                # the previous line used to be
                #   dom.mem_max = domain['maxmem_kb']*1024
                # but domain['maxmem_kb'] changes in self.mem_set as well,
                # and this results in the memory never increasing in fact,
                # the only possible case of nonexisting memory/static-max
                # is dom0, see #307

    def clear_outdated_error_markers(self) -> None:
        # Clear outdated errors.
        for dom in self.dom_dict.values():
            if dom.mem_used is None or dom.paused:
                continue
            # Clear markers excluding VM from memory balance, if:
            #  - VM have responded to previous request (with some safety margin)
            #  - VM request more memory than it has assigned
            # The second condition avoids starving a VM, even when there is
            # some free memory available.
            assert isinstance(dom.mem_actual, int)
            if (
                dom.mem_actual <= dom.last_target + XEN_FREE_MEM_LEFT / 2
                or dom.mem_actual < qubes.qmemman.algo.pref_mem(dom)
            ):
                dom.slow_memset_react = False
                dom.no_progress = False

    # The below works (and is fast), but then 'xm list' shows unchanged memory
    # value.
    def mem_set(self, domid, val) -> None:
        self.log.info("mem-set domain {} to {}".format(domid, val))
        dom = self.dom_dict[domid]
        assert not dom.paused
        dom.last_target = val
        # Can happen in the middle of domain shutdown apparently xc.lowlevel
        # throws exceptions too.
        try:
            self.xc.domain_setmaxmem(
                int(domid), int(val / 1024) + 1024
            )  # LIBXL_MAXMEM_CONSTANT=1024
            self.xc.domain_set_target_mem(int(domid), int(val / 1024))
        except Exception:  # pylint: disable=broad-exception-caught
            pass
        # VM sees about 16MB memory less, so adjust for it here - qmemman
        #  handle Xen view of memory
        # handle Xen view of memory.
        self.xs.write(
            "",
            self.get_xs_path(domid, "target"),
            str(int(val / 1024 - 16 * 1024)),
        )
        if dom.use_hotplug:
            self.xs.write(
                "",
                self.get_xs_path(domid, "static-max"),
                str(int(val / 1024)),
            )

    # This is called at the end of ballooning, when we have Xen free mem
    # already, make sure that past mem_set will not decrease Xen free mem.
    def inhibit_balloon_up(self) -> None:
        self.log.debug("inhibit_balloon_up()")
        for domid, dom in self.dom_dict.items():
            if (
                not dom.paused
                and dom.mem_actual is not None
                and dom.mem_actual + 200 * 1024 < dom.last_target
            ):
                self.log.info(
                    "Preventing balloon up to {}".format(dom.last_target)
                )
                self.mem_set(domid, dom.mem_actual)

    # Perform memory ballooning, across all domains, to add "mem_size" to Xen
    # free memory
    def do_balloon(self, mem_size) -> bool:
        self.log.info("do_balloon(mem_size={!r})".format(mem_size))
        niter = 0
        prev_mem_actual: dict[str, Optional[int]] = {}

        for dom in self.dom_dict.values():
            if not dom.paused:
                dom.no_progress = False

        #: helper array for holding free memory size, CHECK_PERIOD_S seconds
        #: ago, at every loop iteration
        xenfree_ring = [0] * CHECK_PERIOD

        while True:
            self.log.debug("niter={:d}".format(niter))
            self.refresh_mem_actual()
            xenfree = self.get_free_xen_mem()
            self.log.info("xenfree={!r}".format(xenfree))
            if xenfree >= mem_size + XEN_FREE_MEM_MIN:
                self.inhibit_balloon_up()
                return True
            # fail the request if over past CHECK_PERIOD_S seconds,
            # we got less than CHECK_MB_S MB/s on average
            ring_slot = niter % CHECK_PERIOD
            if (
                niter >= CHECK_PERIOD
                and xenfree < xenfree_ring[ring_slot] + CHECK_DELTA
            ):
                return False
            xenfree_ring[ring_slot] = xenfree
            for domid, prev_mem in prev_mem_actual.items():
                dom = self.dom_dict[domid]
                if prev_mem == dom.mem_actual:
                    # domain not responding to memset requests, remove it
                    #  from donors
                    dom.no_progress = True
                    self.log.info(
                        "domain {} stuck at {}".format(domid, dom.mem_actual)
                    )
            memset_reqs = qubes.qmemman.algo.balloon(
                mem_size + XEN_FREE_MEM_LEFT - xenfree, self.dom_dict
            )
            self.log.info("memset_reqs={!r}".format(memset_reqs))
            if len(memset_reqs) == 0:
                return False
            prev_mem_actual = {}
            for domid, memset in memset_reqs:
                self.mem_set(domid, memset)
                prev_mem_actual[domid] = self.dom_dict[domid].mem_actual
            self.log.debug("sleeping for {} s".format(BALLOON_DELAY))
            time.sleep(BALLOON_DELAY)
            niter = niter + 1

    def do_balloon_dom(self, dom_memset: dict) -> bool:
        self.log.info("do_balloon_dom(dom_memset={!r})".format(dom_memset))
        niter = 0
        if not dom_memset:
            return False

        domid_list = list(dom_memset.keys())
        dom_dict = {
            domid: state
            for domid, state in self.dom_dict.items()
            if domid in domid_list
        }

        for _, dom in dom_dict.items():
            if not dom.paused:
                dom.no_progress = False

        mem_set_threshold = 1.1
        succeeded = []
        memset_reqs = {}
        for domid, memset in dom_memset.items():
            dom = dom_dict[domid]
            if memset == 0:
                # Domain hasn't sent meminfo back to the server, it is still at
                # the initial amount. pref_mem can't be calculated yet.
                if dom.mem_used is None:
                    self.log.info(
                        "mem requested for dom '%s' is 0 but meminfo was not "
                        + "reported back, skipping ballooning",
                        domid,
                    )
                    succeeded.append(domid)
                    continue
                mem_pref = qubes.qmemman.algo.pref_mem(dom)
                memset_reqs[domid] = mem_pref
                diff = round(getattr(dom, "mem_actual", 0) / mem_pref, 2)
                self.log.info(
                    "mem requested for dom '%s' is 0, using its pref '%s' while"
                    + " actual mem is '%s' (%sx)",
                    domid,
                    mem_pref,
                    dom.mem_actual,
                    diff,
                )
            else:
                memset_reqs[domid] = memset
                diff = round(dom.mem_actual / memset, 2)
                self.log.info(
                    "mem requested for dom '%s' is '%s' while actual mem is "
                    + "'%s' (%sx)",
                    domid,
                    memset,
                    dom.mem_actual,
                    diff,
                )

        actual_mem_ring: dict[str, list[int]] = {}
        while True:
            self.refresh_mem_actual(domid_list)
            for domid, dom in dom_dict.items():
                if domid in succeeded:
                    continue
                assert isinstance(dom.mem_actual, int)
                if niter > 0 and niter % 10 == 0 and dom_memset[domid] == 0:
                    mem_pref = qubes.qmemman.algo.pref_mem(dom)
                    if mem_pref != memset_reqs[domid]:
                        memset_reqs[domid] = mem_pref
                        self.log.info("adjusted pref to '%s'", mem_pref)
                diff = round(dom.mem_actual / memset_reqs[domid], 2)
                if domid not in succeeded and (
                    diff <= mem_set_threshold or dom.paused
                ):
                    succeeded.append(domid)
                self.log.debug(
                    "round '%d' dom '%s' has actual mem of %s (%sx)",
                    niter,
                    dom.domid,
                    dom.mem_actual,
                    diff,
                )
            if all(dom in succeeded for dom in domid_list):
                return True
            slow = []
            for domid, dom in dom_dict.items():
                if domid in succeeded:
                    continue
                assert isinstance(dom.mem_actual, int)
                actual_mem_ring.setdefault(domid, []).append(dom.mem_actual)
                if niter >= CHECK_PERIOD:
                    ring = actual_mem_ring[domid]
                    transfer_speed_mib = int(
                        (ring[-LAST_SECOND] - ring[-1]) / 1024**2
                    )
                    if transfer_speed_mib < CHECK_MB_S:
                        self.log.warning(
                            "slow transfer speed of %sMiB/s on the last second",
                            transfer_speed_mib,
                        )
                        slow.append(domid)
            if any(dom in slow for dom in domid_list):
                return False
            for domid, memset in memset_reqs.items():
                if domid in succeeded:
                    continue
                self.mem_set(domid, memset)
            self.log.debug("sleeping for {}s".format(BALLOON_DELAY))
            time.sleep(BALLOON_DELAY)
            niter += 1

    def refresh_meminfo(self, domid, untrusted_meminfo_key) -> None:
        self.log.debug(
            "refresh_meminfo(domid={}, untrusted_meminfo_key={!r})".format(
                domid, untrusted_meminfo_key
            )
        )

        qubes.qmemman.algo.refresh_meminfo_for_domain(
            self.dom_dict[domid], untrusted_meminfo_key
        )
        self.do_balance()

    # Does the computed balance request give memory to a domain below its
    # preferred memory, or is Xen free memory too low?
    def is_balance_req_urgent(self, memset_reqs, xenfree) -> bool:
        # If xenfree to low, return immediately.
        if XEN_FREE_MEM_LEFT - xenfree > MIN_MEM_CHANGE_WHEN_UNDER_PREF:
            self.log.debug("xenfree is too low, returning")
            return True

        for domid, memset in memset_reqs:
            last_target = self.dom_dict[domid].last_target
            mem_change = memset - last_target
            pref = qubes.qmemman.algo.pref_mem(self.dom_dict[domid])

            if (
                0 < last_target < pref
                and mem_change > MIN_MEM_CHANGE_WHEN_UNDER_PREF
            ):
                self.log.info(
                    "dom {} is below pref, allowing balance".format(domid)
                )
                return True
        return False

    # Is the computed balance request big enough so that we do not trash with
    # small adjustments.
    def is_balance_req_significant(self, memset_reqs, xenfree) -> bool:
        self.log.debug(
            "is_balance_req_significant(memset_reqs={}, xenfree={})".format(
                memset_reqs, xenfree
            )
        )

        if self.is_balance_req_urgent(memset_reqs, xenfree):
            return True

        total_mem_transfer = 0
        # Memory that the request takes from (or gives back to) Xen free
        # memory. Do not use the distance of xenfree from XEN_FREE_MEM_LEFT:
        # balance() leaves 0.1% of the balanced memory (and any memory above
        # all domains' maxmem) free on purpose, so that distance never goes
        # to zero and would make every small request significant.
        total_mem_change = 0
        for domid, memset in memset_reqs:
            mem_change = memset - self.dom_dict[domid].last_target
            total_mem_transfer += abs(mem_change)
            total_mem_change += mem_change

        ret = (
            total_mem_transfer + abs(total_mem_change)
            > MIN_TOTAL_MEMORY_TRANSFER
        )
        self.log.debug("is_balance_req_significant return {}".format(ret))
        return ret

    def postpone_balance(self, xenfree) -> bool:
        """Rate limit balances that only redistribute surplus memory.

        Every meminfo update changes the proportional share of every domain,
        so without a limit memory is moved back and forth between all domains
        several times per second. Such a balance is postponed until
        :py:data:`MIN_SURPLUS_BALANCE_INTERVAL_S` after the previous balance
        (later updates do not move that time) and recomputed then from the
        current state, see :py:attr:`deferred_balance_time`. The caller must
        not postpone requests that give memory to a domain below its preferred
        memory or that are needed because Xen free memory is too low; requests
        made when there is not enough memory for every domain's preferred
        memory, after a domain's used memory grew by more than
        :py:data:`MAX_GROWTH_WITHOUT_BALANCE`, or after a domain reported its
        used memory for the first time, are not postponed either. A request
        that uses a maximum raised by dom0 is not postponed by the caller,
        see :py:meth:`is_balance_req_for_raised_max`.
        """
        if self.last_balance_time is None:
            return False
        now = time.monotonic()
        due = self.last_balance_time + MIN_SURPLUS_BALANCE_INTERVAL_S
        if now >= due:
            return False
        for domid, dom in self.dom_dict.items():
            if dom.mem_used is None or dom.mem_max is None:
                continue
            used = self.last_balance_used.get(domid)
            # A new domain should get its share at once.
            if used is None:
                return False
            # A growing domain's target is not raised until it is below its
            # preferred memory, by then a fast growing domain could run out
            # of it. Count the growth only up to maxmem (the reported value
            # is not trusted) and only while the domain can get more memory.
            if dom.last_target < dom.mem_max and (
                min(dom.mem_used, dom.mem_max) - min(used, dom.mem_max)
                > MAX_GROWTH_WITHOUT_BALANCE
            ):
                return False
        mem_dict = qubes.qmemman.algo.mem_info(
            xenfree - XEN_FREE_MEM_LEFT, self.dom_dict
        )
        if mem_dict["total_available_mem"] <= 0:
            return False
        if self.deferred_balance_time is None:
            self.deferred_balance_time = due
        self.log.debug("balance postponed by {:.1f}s".format(due - now))
        return True

    def is_balance_req_for_raised_max(self, memset_reqs) -> bool:
        """Does the request give a domain more than its maximum memory at
        the last balance?

        With enough memory no target is above the domain's maximum. So
        dom0 raised that maximum since (``memory/hotplug-max`` or
        ``memory/static-max``), and the old one held the domain back. Its
        new share is not surplus moved around, so it is not postponed.
        """
        return any(
            memset > self.last_balance_max.get(domid, memset)
            for domid, memset in memset_reqs
        )

    def print_stats(self, xenfree, memset_reqs) -> None:
        for domid, dom in self.dom_dict.items():
            if dom.mem_used is not None:
                self.log.info(
                    "stat: dom {!r} act={} pref={} last_target={}"
                    "{}{}{}".format(
                        domid,
                        dom.mem_actual,
                        qubes.qmemman.algo.pref_mem(dom),
                        dom.last_target,
                        " paused" if dom.paused else "",
                        " no_progress" if dom.no_progress else "",
                        (" slow_memset_react" if dom.slow_memset_react else ""),
                    )
                )

        self.log.info(
            "stat: xenfree={} memset_reqs={}".format(xenfree, memset_reqs)
        )

    def debug_stuck_balance(
        self, stuck_domid, memset_reqs, prev_mem_actual
    ) -> None:
        for req in memset_reqs:
            domid, mem = req
            if domid == stuck_domid:
                # All donors have been processed.
                break
            dom = self.dom_dict[domid]
            # Allow some small margin.
            assert isinstance(dom.mem_actual, int)
            if dom.mem_actual > dom.last_target + XEN_FREE_MEM_LEFT / 4:
                # VM didn't react to memory request at all, remove from donors.
                if prev_mem_actual[domid] == dom.mem_actual:
                    self.log.warning(
                        "dom {!r} did not react to memory request (holds {}, "
                        "requested balloon down to {})".format(
                            domid,
                            dom.mem_actual,
                            mem,
                        )
                    )
                    dom.no_progress = True
                else:
                    self.log.warning(
                        "dom {!r} still holds more memory than assigned ({} > "
                        "{})".format(
                            domid,
                            dom.mem_actual,
                            mem,
                        )
                    )
                    dom.slow_memset_react = True

    def do_balance(self) -> None:
        self.log.debug("do_balance()")
        if os.path.isfile("/var/run/qubes/do-not-membalance"):
            self.log.debug("do-not-membalance file present, returning")
            return

        self.refresh_mem_actual()
        self.clear_outdated_error_markers()
        xenfree = self.get_free_xen_mem()
        memset_reqs = qubes.qmemman.algo.balance(
            xenfree - XEN_FREE_MEM_LEFT, self.dom_dict
        )
        if not self.is_balance_req_urgent(memset_reqs, xenfree) and (
            not self.is_balance_req_significant(memset_reqs, xenfree)
            or (
                not self.is_balance_req_for_raised_max(memset_reqs)
                and self.postpone_balance(xenfree)
            )
        ):
            self.update_avail_mem_file(xenfree)
            return
        self.last_balance_time = time.monotonic()
        self.deferred_balance_time = None
        self.last_balance_used = {
            domid: dom.mem_used
            for domid, dom in self.dom_dict.items()
            if dom.mem_used is not None
        }
        self.last_balance_max = {
            domid: dom.mem_max
            for domid, dom in self.dom_dict.items()
            if dom.mem_used is not None and dom.mem_max is not None
        }

        self.print_stats(xenfree, memset_reqs)

        prev_mem_actual: dict[str, Optional[int]] = {}
        for domid, dom in self.dom_dict.items():
            prev_mem_actual[domid] = dom.mem_actual
        for req in memset_reqs:
            domid, mem = req
            dom = self.dom_dict[domid]
            # Force to always have at least 0.9*XEN_FREE_MEM_LEFT (some margin
            # for rounding errors). Before giving memory to domain, ensure that
            # others have gave it back. If not, wait a little.
            ntries = 5
            while (
                self.get_free_xen_mem() - (mem - dom.mem_actual)
                < 0.9 * XEN_FREE_MEM_LEFT
            ):
                self.log.debug(
                    "do_balance dom={!r} sleeping ntries={}".format(
                        domid, ntries
                    )
                )
                time.sleep(BALLOON_DELAY)
                self.refresh_mem_actual()
                if dom.paused:
                    break
                ntries -= 1
                if ntries <= 0:
                    # Waiting hasn't helped. Find which domain got stuck and
                    # abort balance (after distributing what we have).
                    self.debug_stuck_balance(
                        domid, memset_reqs, prev_mem_actual
                    )
                    assert isinstance(dom.mem_actual, int)
                    self.mem_set(
                        domid,
                        self.get_free_xen_mem()
                        + dom.mem_actual
                        - XEN_FREE_MEM_LEFT,
                    )
                    # distribute the rest later, even without meminfo updates
                    self.deferred_balance_time = (
                        time.monotonic() + MIN_SURPLUS_BALANCE_INTERVAL_S
                    )
                    self.refresh_mem_actual()
                    self.update_avail_mem_file(self.get_free_xen_mem())
                    return

            if dom.paused:
                continue
            self.mem_set(domid, mem)

        # mem_actual must include the targets just set
        self.refresh_mem_actual()
        self.update_avail_mem_file(self.get_free_xen_mem())

    def update_avail_mem_file(self, xenfree) -> None:
        mem_dict = qubes.qmemman.algo.mem_info(
            xenfree - XEN_FREE_MEM_LEFT, self.dom_dict
        )
        avail_mem = mem_dict["total_available_mem"]
        if avail_mem == self.last_avail_mem:
            return
        avail_mem_file = qubes.config.qmemman_avail_mem_file
        avail_mem_file_tmp = Path(avail_mem_file).with_suffix(".tmp")
        try:
            with open(avail_mem_file_tmp, "w", encoding="ascii") as file:
                file.write(str(avail_mem))
            os.chmod(avail_mem_file_tmp, 0o644)
            os.replace(avail_mem_file_tmp, avail_mem_file)
        except OSError:
            self.log.exception("Failed to write {}".format(avail_mem_file))
            return
        self.last_avail_mem = avail_mem
