#
# The Qubes OS Project, https://www.qubes-os.org/
#
# Copyright (C) 2022 Marek Marczykowski-Górecki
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
import importlib
import os
import sys
import tempfile
import types
import unittest.mock

import qubes.config
import qubes.qmemman.domainstate
import qubes.qmemman.algo

import qubes.tests

MB = 1024 * 1024


def import_qmemman_module(name):
    """Import a module that needs the Xen python bindings.

    Outside of dom0 the bindings are usually missing; then import the module
    with empty stub modules, which are not left in sys.modules (other tests
    check there whether Xen is available).
    """
    try:
        return importlib.import_module(name)
    except ImportError:
        pass
    stubs = {
        mod: types.ModuleType(mod)
        for mod in ("xen", "xen.lowlevel", "xen.lowlevel.xc", "xen.lowlevel.xs")
    }
    stubs["xen"].lowlevel = stubs["xen.lowlevel"]
    stubs["xen.lowlevel"].xc = stubs["xen.lowlevel.xc"]
    stubs["xen.lowlevel"].xs = stubs["xen.lowlevel.xs"]
    saved = {mod: sys.modules.get(mod) for mod in stubs}
    sys.modules.update(stubs)
    try:
        return importlib.import_module(name)
    finally:
        for mod, orig in saved.items():
            if orig is None:
                del sys.modules[mod]
            else:
                sys.modules[mod] = orig


systemstate = import_qmemman_module("qubes.qmemman.systemstate")
qmemmand = import_qmemman_module("qubes.tools.qmemmand")


def construct_dominfo(
    domid,
    mem_used=None,
    mem_max=None,
    mem_actual=None,
    mem_current=0,
    last_target=0,
    use_hotplug=False,
):
    dom = qubes.qmemman.domainstate.DomainState(domid)
    dom.mem_used = mem_used
    dom.mem_max = mem_max
    dom.mem_actual = mem_actual
    dom.mem_current = mem_current
    dom.last_target = last_target
    dom.use_hotplug = use_hotplug
    return dom


class TC_00_Qmemman_algo(qubes.tests.QubesTestCase):
    def test_000_meminfo(self):
        self.assertEqual(
            qubes.qmemman.algo.sanitize_and_parse_meminfo(b"4096"), 4096 * 1024
        )
        self.assertIsNone(qubes.qmemman.algo.sanitize_and_parse_meminfo(b""))
        self.assertIsNone(
            qubes.qmemman.algo.sanitize_and_parse_meminfo(b"a4096")
        )
        self.assertIsNone(
            qubes.qmemman.algo.sanitize_and_parse_meminfo(b"4096a")
        )
        self.assertIsNone(
            qubes.qmemman.algo.sanitize_and_parse_meminfo(b"4096 1024")
        )
        self.assertIsNone(
            qubes.qmemman.algo.sanitize_and_parse_meminfo(b"4096\n1024")
        )

    def test_010_pref_mem_dom0(self):
        dom = qubes.qmemman.domainstate.DomainState("0")
        dom.mem_used = int(1024 * MB)
        dom.mem_max = int(4096 * MB)
        self.assertEqual(qubes.qmemman.algo.pref_mem(dom), int(1681.2 * MB))
        dom.mem_used = int(5000 * MB)
        self.assertEqual(qubes.qmemman.algo.pref_mem(dom), int(4096 * MB))

    def test_011_pref_mem_domU(self):  # pylint: disable=invalid-name
        dom = qubes.qmemman.domainstate.DomainState("10")
        dom.mem_used = int(1024 * MB)
        dom.mem_max = int(4096 * MB)
        self.assertEqual(qubes.qmemman.algo.pref_mem(dom), int(1331.2 * MB))
        dom.mem_used = int(5000 * MB)
        self.assertEqual(qubes.qmemman.algo.pref_mem(dom), int(4096 * MB))

    def test_020_needed_mem(self):
        dom = qubes.qmemman.domainstate.DomainState("10")
        dom.mem_used = int(1024 * MB)
        dom.mem_max = int(4096 * MB)
        dom.mem_actual = int(1024 * MB)
        self.assertEqual(qubes.qmemman.algo.needed_mem(dom), int(307.2 * MB))

        dom.mem_actual = int(2024 * MB)
        self.assertEqual(
            qubes.qmemman.algo.needed_mem(dom), int(-692.800001 * MB)
        )

    def test_100_balloon(self):
        domains = {
            "0": construct_dominfo(
                "0",
                mem_used=int(1024 * MB),
                mem_max=int(4096 * MB),
                mem_actual=int(1736 * MB),
                mem_current=int(1736 * MB),
            ),
            "1": construct_dominfo(
                "1",
                mem_used=int(1024 * MB),
                mem_max=int(4096 * MB),
                mem_actual=int(1536 * MB),
                mem_current=int(1536 * MB),
            ),
            # at pref_mem
            "2": construct_dominfo(
                "2",
                mem_used=int(4096 * MB),
                mem_max=int(4096 * MB),
                mem_actual=int(4096 * MB),
                mem_current=int(4096 * MB),
            ),
            # no meminfo at all
            "3": construct_dominfo(
                "3",
                mem_used=None,
                mem_max=int(4096 * MB),
                mem_actual=int(4096 * MB),
                mem_current=int(4096 * MB),
            ),
        }
        result = qubes.qmemman.algo.balloon(int(400 * MB), domains)
        expected = []
        self.assertEqual(result, expected)
        domains["1"].mem_used = int(512 * MB)

        result = qubes.qmemman.algo.balloon(int(400 * MB), domains)
        released = sum(domains[l[0]].mem_current - l[1] for l in result)
        expected = [("0", 1794242737), ("1", 1196296014)]
        self.assertGreater(released, int(400 * MB))
        # should be within about 5% margin
        self.assertLess(released - int(400 * MB), int(21 * MB))
        self.assertEqual(result, expected)

    def test_200_balance_when_enough_mem(self):
        domains = {
            "0": construct_dominfo(
                "0",
                mem_used=int(1024 * MB),
                mem_max=int(4096 * MB),
                mem_actual=int(1736 * MB),
                mem_current=int(1736 * MB),
            ),
            "1": construct_dominfo(
                "1",
                mem_used=int(1024 * MB),
                mem_max=int(4096 * MB),
                mem_actual=int(1536 * MB),
                mem_current=int(1536 * MB),
            ),
            # at maxmem
            "2": construct_dominfo(
                "2",
                mem_used=int(4096 * MB),
                mem_max=int(4096 * MB),
                mem_actual=int(4096 * MB),
                mem_current=int(4096 * MB),
            ),
            # no meminfo at all
            "3": construct_dominfo(
                "3",
                mem_used=None,
                mem_max=int(4096 * MB),
                mem_actual=int(4096 * MB),
                mem_current=int(4096 * MB),
            ),
            # at pref_mem, but can get more
            "4": construct_dominfo(
                "4",
                mem_used=int(1536 * MB),
                mem_max=int(4096 * MB),
                mem_actual=int(1536 * MB),
                mem_current=int(1536 * MB),
            ),
            # low maxmem
            "5": construct_dominfo(
                "5",
                mem_used=int(512 * MB),
                mem_max=int(1024 * MB),
                mem_actual=int(768 * MB),
                mem_current=int(768 * MB),
            ),
        }
        total_pref_mem = sum(
            qubes.qmemman.algo.pref_mem(dom)
            for dom in domains.values()
            if dom.mem_used is not None
        )
        # xen_free_mem is ignored, use dummy 0 there
        result = qubes.qmemman.algo.balance_when_enough_mem(
            domains, 0, total_pref_mem, int(4096 * MB)
        )
        total_allocated = sum(l[1] - domains[l[0]].mem_actual for l in result)
        # FIXME: the current algo is broken here, thus +5%
        self.assertLess(total_allocated, int(4096 * MB) * 1.05)
        # should be no repeats
        self.assertEqual(
            len(result),
            len(set(x[0] for x in result)),
            "repeated requests in {!r}".format(result),
        )
        # no meminfo -> no adjustment
        self.assertNotIn(("3", unittest.mock.ANY), result)
        # pref_mem==maxmem==current, shouldn't adjust
        request = [x for x in result if x[0] == "2"][0]
        self.assertEqual(request[1], domains["2"].mem_actual)

        # bigger pref_mem -> bigger target
        request1 = [x for x in result if x[0] == "1"][0]  # mem_used 1GB
        request2 = [x for x in result if x[0] == "4"][0]  # mem_used 1.5GB
        self.assertGreater(request2[1], request1[1])

        # verify all requests exactly, when changing the algorithm this needs
        # to be re-validated manually
        self.assertEqual(
            result,
            [
                ("0", 3068708976),
                ("1", 2548378128),
                ("2", 4294967296),
                ("4", 3537898734),
                ("5", 1073741824),
            ],
        )

    def test_250_balance_when_low_on_mem(self):
        domains = {
            # below pref_mem
            "0": construct_dominfo(
                "0",
                mem_used=int(1024 * MB),
                mem_max=int(4096 * MB),
                mem_actual=int(768 * MB),
                mem_current=int(768 * MB),
            ),
            "1": construct_dominfo(
                "1",
                mem_used=int(1024 * MB),
                mem_max=int(4096 * MB),
                mem_actual=int(1536 * MB),
                mem_current=int(1536 * MB),
            ),
            # at maxmem
            "2": construct_dominfo(
                "2",
                mem_used=int(4096 * MB),
                mem_max=int(4096 * MB),
                mem_actual=int(4096 * MB),
                mem_current=int(4096 * MB),
            ),
            # no meminfo at all
            "3": construct_dominfo(
                "3",
                mem_used=None,
                mem_max=int(4096 * MB),
                mem_actual=int(4096 * MB),
                mem_current=int(4096 * MB),
            ),
            # at pref_mem, but can get more
            "4": construct_dominfo(
                "4",
                mem_used=int(1536 * MB),
                mem_max=int(4096 * MB),
                mem_actual=int(1536 * MB),
                mem_current=int(1536 * MB),
            ),
            # low maxmem
            "5": construct_dominfo(
                "5",
                mem_used=int(512 * MB),
                mem_max=int(1024 * MB),
                mem_actual=int(768 * MB),
                mem_current=int(768 * MB),
            ),
        }
        # call "balance" instead of "balance_when_low_on_mem" directly,
        # to collect donors/acceptors list
        result = qubes.qmemman.algo.balance(int(50 * MB), domains)
        # should be no repeats
        self.assertEqual(
            len(result),
            len(set(x[0] for x in result)),
            "repeated requests in {!r}".format(result),
        )
        # no meminfo -> no adjustment
        self.assertNotIn(("3", unittest.mock.ANY), result)
        for domid, target in result:
            if domains[domid].mem_used > domains[domid].mem_actual:
                # no domain should get less, if already below pref_mem
                self.assertGreaterEqual(
                    target,
                    domains[domid].mem_actual,
                    "Request for {} reduces in {!r}".format(domid, result),
                )
            else:
                # otherwise it _should_ get reduced
                self.assertLess(
                    target,
                    domains[domid].mem_actual,
                    "Request for {} increases in {!r}".format(domid, result),
                )

        # verify all requests exactly, when changing the algorithm this needs
        # to be re-validated manually
        self.assertEqual(
            result,
            [
                ("1", 1395864371),
                ("5", 697932185),
            ],
        )


class FakeXen:
    """Replacement for xen.lowlevel.xc.xc and xen.lowlevel.xs.xs.

    Domains reach a new memory target immediately.
    """

    def __init__(self, total_mem):
        self.total_mem = total_mem
        self.mem = {}
        self.mem_max = {}
        # memory/hotplug-max, set for a qube with memory hotplug
        self.hotplug_max = {}
        self.target_writes = []
        # domains that do not give memory back
        self.stuck = set()
        # paused domains
        self.paused = set()

    def add_domain(self, domid, mem, mem_max):
        self.mem[domid] = mem
        self.mem_max[domid] = mem_max

    # xen.lowlevel.xc.xc
    def physinfo(self):
        return {
            "total_memory": self.total_mem // 1024,
            "free_memory": (self.total_mem - sum(self.mem.values())) // 1024,
        }

    def domain_getinfo(self):
        return [
            {
                "domid": int(domid),
                "paused": domid in self.paused,
                "dying": False,
                "mem_kb": mem // 1024,
            }
            for domid, mem in self.mem.items()
        ]

    def domain_setmaxmem(self, domid, maxmem_kb):
        pass

    def domain_set_target_mem(self, domid, target_kb):
        domid = str(domid)
        if domid not in self.stuck or target_kb * 1024 > self.mem[domid]:
            self.mem[domid] = target_kb * 1024

    # xen.lowlevel.xs.xs
    def read(self, _transaction, path):
        domid, key = path.split("/")[3], path.split("/")[-1]
        if key == "hotplug-max" and domid in self.hotplug_max:
            return str(self.hotplug_max[domid] // 1024).encode()
        if key == "static-max" and domid in self.mem_max:
            return str(self.mem_max[domid] // 1024).encode()
        return None

    def write(self, _transaction, path, value):
        if path.endswith("/memory/target"):
            self.target_writes.append((path.split("/")[3], int(value)))


def converge(dom_dict, xen_free_mem):
    """Apply balance() requests as if all domains reached their targets.

    Return the new free memory (as passed to balance()).
    """
    for _ in range(10):
        for domid, target in qubes.qmemman.algo.balance(xen_free_mem, dom_dict):
            dom = dom_dict[domid]
            xen_free_mem -= target - dom.mem_actual
            dom.mem_actual = dom.mem_current = dom.last_target = target
    return xen_free_mem


class TC_10_Qmemman_significance(qubes.tests.QubesTestCase):
    def setUp(self):
        super().setUp()
        self.system_state = systemstate.SystemState()

    def is_significant(self, xen_free_mem):
        reqs = qubes.qmemman.algo.balance(
            xen_free_mem, self.system_state.dom_dict
        )
        return self.system_state.is_balance_req_significant(
            reqs, xen_free_mem + systemstate.XEN_FREE_MEM_LEFT
        ), sum(
            abs(target - self.system_state.dom_dict[domid].last_target)
            for domid, target in reqs
        )

    def add_domains(self, count, mem_used, mem_max, mem_actual):
        for domid in range(count):
            self.system_state.dom_dict[str(domid)] = construct_dominfo(
                str(domid),
                mem_used=mem_used + domid * 20 * MB,
                mem_max=mem_max,
                mem_actual=mem_actual,
                mem_current=mem_actual,
                last_target=mem_actual,
            )

    def test_000_rounding_margin_is_not_significant(self):
        # 128 GiB machine: balance() leaves 0.1% (~130 MiB) of the memory free
        self.add_domains(16, 5600 * MB, 64 * 1024 * MB, 1024 * MB)
        xen_free_mem = converge(
            self.system_state.dom_dict, 128 * 1024 * MB - 16 * 1024 * MB
        )
        self.assertGreater(xen_free_mem, 100 * MB)
        self.system_state.dom_dict["3"].mem_used += 30 * MB
        significant, transfer = self.is_significant(xen_free_mem)
        self.assertLess(transfer, systemstate.MIN_TOTAL_MEMORY_TRANSFER)
        self.assertFalse(significant)

    def test_001_unassignable_free_memory_is_not_significant(self):
        # every domain is at its maxmem, 2 GiB of Xen memory cannot be assigned
        self.add_domains(4, 1024 * MB, 4000 * MB, 4000 * MB)
        xen_free_mem = converge(self.system_state.dom_dict, 2048 * MB)
        self.system_state.dom_dict["2"].mem_used += 40 * MB
        significant, transfer = self.is_significant(xen_free_mem)
        self.assertEqual(transfer, 0)
        self.assertFalse(significant)

    def test_002_free_memory_to_assign_is_significant(self):
        self.add_domains(16, 5600 * MB, 64 * 1024 * MB, 1024 * MB)
        xen_free_mem = converge(
            self.system_state.dom_dict, 128 * 1024 * MB - 16 * 1024 * MB
        )
        significant, _ = self.is_significant(xen_free_mem + 120 * MB)
        self.assertTrue(significant)

    def test_003_big_transfer_is_significant(self):
        self.add_domains(16, 5600 * MB, 64 * 1024 * MB, 1024 * MB)
        xen_free_mem = converge(
            self.system_state.dom_dict, 128 * 1024 * MB - 16 * 1024 * MB
        )
        self.system_state.dom_dict["3"].mem_used += 100 * MB
        significant, transfer = self.is_significant(xen_free_mem)
        self.assertGreater(transfer, systemstate.MIN_TOTAL_MEMORY_TRANSFER)
        self.assertTrue(significant)


class TC_20_Qmemman_do_balance(qubes.tests.QubesTestCase):
    def setUp(self):
        super().setUp()
        self.now = 1000.0
        fake_time = unittest.mock.Mock()
        fake_time.monotonic.side_effect = lambda: self.now
        fake_time.sleep.side_effect = self.sleep
        patch = unittest.mock.patch.object(systemstate, "time", fake_time)
        patch.start()
        self.addCleanup(patch.stop)
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        self.avail_mem_file = os.path.join(tmpdir.name, "qmemman-avail-mem")
        patch = unittest.mock.patch.object(
            qubes.config, "qmemman_avail_mem_file", self.avail_mem_file
        )
        patch.start()
        self.addCleanup(patch.stop)

        self.xen = FakeXen(8192 * MB)
        self.system_state = systemstate.SystemState()
        self.system_state.xc = self.system_state.xs = self.xen
        self.system_state.all_phys_mem = 8192 * MB
        for domid, mem_used, mem_max in (
            ("0", 1024, 4096),
            ("1", 400, 4000),
            ("2", 600, 4000),
            ("3", 800, 4000),
        ):
            self.xen.add_domain(domid, 1024 * MB, mem_max * MB)
            self.system_state.add_domain(domid)
            self.system_state.dom_dict[domid].mem_used = mem_used * MB
        self.system_state.do_balance()
        self.now += 60
        self.xen.target_writes.clear()

    def sleep(self, seconds):
        self.now += seconds

    def request(self):
        """Return (significant, any domain below pref) for the current state"""
        self.system_state.refresh_mem_actual()
        xenfree = self.system_state.get_free_xen_mem()
        reqs = qubes.qmemman.algo.balance(
            xenfree - systemstate.XEN_FREE_MEM_LEFT,
            self.system_state.dom_dict,
        )
        below_pref = any(
            0 < dom.last_target < qubes.qmemman.algo.pref_mem(dom)
            for dom in self.system_state.dom_dict.values()
        )
        return (
            self.system_state.is_balance_req_significant(reqs, xenfree),
            below_pref,
        )

    def set_used(self, domid, mem_used):
        self.system_state.dom_dict[domid].mem_used = mem_used * MB

    def avail_mem(self):
        self.system_state.refresh_mem_actual()
        xenfree = self.system_state.get_free_xen_mem()
        return qubes.qmemman.algo.mem_info(
            xenfree - systemstate.XEN_FREE_MEM_LEFT, self.system_state.dom_dict
        )["total_available_mem"]

    def test_000_surplus_balance_rate_limited(self):
        # first change after a quiet period: balanced at once
        self.set_used("1", 500)
        self.assertEqual(self.request(), (True, False))
        self.system_state.do_balance()
        self.assertNotEqual(self.xen.target_writes, [])
        first_balance = self.now
        self.xen.target_writes.clear()

        # next change 1s later only moves surplus memory: postponed
        self.now += 1
        self.set_used("1", 400)
        self.assertEqual(self.request(), (True, False))
        self.system_state.do_balance()
        self.assertEqual(self.xen.target_writes, [])
        due = first_balance + systemstate.MIN_SURPLUS_BALANCE_INTERVAL_S
        self.assertEqual(self.system_state.deferred_balance_time, due)

        # later changes do not move the deadline
        self.now += 2
        self.set_used("2", 700)
        self.system_state.do_balance()
        self.assertEqual(self.xen.target_writes, [])
        self.assertEqual(self.system_state.deferred_balance_time, due)

        # deferred balance, as called by qmemmand's timer
        self.now = due
        self.system_state.deferred_balance_time = None
        self.system_state.do_balance()
        self.assertNotEqual(self.xen.target_writes, [])
        self.assertIsNone(self.system_state.deferred_balance_time)
        self.assertEqual(self.request(), (False, False))

    def test_001_balance_for_domain_below_pref_not_postponed(self):
        self.set_used("1", 200)
        self.system_state.do_balance()
        self.xen.target_writes.clear()
        self.now += 1
        # domain 1 now needs more than its current target; it grew by less
        # than MAX_GROWTH_WITHOUT_BALANCE, so no other rule applies
        self.set_used("1", 450)
        self.assertEqual(self.request(), (True, True))
        self.system_state.do_balance()
        self.assertIn("1", [domid for domid, _ in self.xen.target_writes])
        self.assertEqual(self.request(), (False, False))

    def test_002_balance_when_low_on_memory_not_postponed(self):
        self.set_used("0", 1900)
        self.set_used("1", 1350)
        self.set_used("2", 1500)
        self.set_used("3", 800)
        self.system_state.do_balance()
        self.now += 60
        self.set_used("1", 1500)
        self.system_state.do_balance()
        self.assertNotEqual(self.xen.target_writes, [])
        self.assertGreater(self.avail_mem(), 0)
        self.xen.target_writes.clear()
        self.now += 1
        # sum of pref_mem() above all memory, with each domain's growth
        # within MAX_GROWTH_WITHOUT_BALANCE: donors are squeezed to their
        # pref_mem() before acceptors get anything
        self.set_used("1", 1750)
        self.set_used("2", 1750)
        self.assertLessEqual(self.avail_mem(), 0)
        self.system_state.do_balance()
        self.assertNotEqual(self.xen.target_writes, [])

    def test_003_balance_with_low_xen_free_memory_not_postponed(self):
        self.set_used("1", 500)
        self.system_state.do_balance()
        self.xen.target_writes.clear()
        self.now += 1
        # memory taken by something else, e.g. a domain being created
        self.xen.mem["99"] = 300 * MB
        self.system_state.do_balance()
        self.assertNotEqual(self.xen.target_writes, [])

    def test_005_balance_for_fast_growing_domain_not_postponed(self):
        self.set_used("1", 500)
        self.system_state.do_balance()
        self.xen.target_writes.clear()
        self.now += 1
        # domain 1 grows, still below its target: rate limited ...
        self.set_used("1", 750)
        self.assertEqual(self.request(), (True, False))
        self.system_state.do_balance()
        self.assertEqual(self.xen.target_writes, [])
        # ... until it grew by more than MAX_GROWTH_WITHOUT_BALANCE since the
        # last balance: give it more memory before it runs out
        self.now += 0.5
        self.set_used("1", 850)
        self.assertEqual(self.request(), (True, False))
        self.system_state.do_balance()
        self.assertIn("1", [domid for domid, _ in self.xen.target_writes])

    def test_006_new_domain_balanced_at_first_meminfo(self):
        self.set_used("1", 500)
        self.system_state.do_balance()
        self.now += 1
        # qubesd gets memory for a new qube, libxl creates it with 400 MiB
        # and memory/target 16 MiB lower
        self.assertTrue(self.system_state.do_balloon(450 * MB))
        self.xen.add_domain("4", 400 * MB, 4000 * MB)
        self.system_state.add_domain("4")
        self.system_state.dom_dict["4"].last_target = 384 * MB
        self.xen.target_writes.clear()
        self.now += 2
        # its first report: needs less than it has (not urgent), but it
        # should get its share without waiting for the deferred balance
        self.system_state.refresh_meminfo("4", str(240 * 1024).encode())
        self.assertIn("4", [domid for domid, _ in self.xen.target_writes])
        self.xen.target_writes.clear()
        # later reports are rate limited as usual
        self.now += 1
        self.set_used("4", 390)
        self.assertEqual(self.request(), (True, False))
        self.system_state.do_balance()
        self.assertEqual(self.xen.target_writes, [])

    def test_007_growth_bypass_not_triggered_by_capped_counter(self):
        # domain 3 is limited to 1200 MiB and already got it
        self.xen.mem_max["3"] = 1200 * MB
        self.system_state.do_balance()
        self.now += 60
        self.set_used("1", 500)
        self.system_state.do_balance()
        self.xen.target_writes.clear()
        self.now += 1
        # domain 1 shrinks back: a surplus-only request, rate limited ...
        self.set_used("1", 400)
        self.assertEqual(self.request(), (True, False))
        # ... also while domain 3 reports ever larger numbers
        for step in range(1, 6):
            self.set_used("3", 800 + 301 * step)
            self.system_state.do_balance()
            self.now += 0.5
        self.assertEqual(self.xen.target_writes, [])
        self.assertIsNotNone(self.system_state.deferred_balance_time)

    def postpone(self):
        self.system_state.refresh_mem_actual()
        return self.system_state.postpone_balance(
            self.system_state.get_free_xen_mem()
        )

    def test_008_growth_counted_up_to_maxmem(self):
        self.system_state.last_balance_time = self.now - 1
        dom3 = self.system_state.dom_dict["3"]
        self.assertLess(dom3.last_target, 4000 * MB)
        # domain 3 reported more than its maxmem already at the last balance
        self.system_state.last_balance_used["3"] = 5000 * MB
        dom3.mem_used = 5301 * MB
        self.assertTrue(self.postpone())
        # real growth below maxmem still counts
        self.system_state.last_balance_used["3"] = 800 * MB
        dom3.mem_used = 1101 * MB
        self.assertFalse(self.postpone())

    def test_009_growth_of_domain_at_maxmem_ignored(self):
        self.system_state.last_balance_time = self.now - 1
        dom3 = self.system_state.dom_dict["3"]
        dom3.last_target = 4000 * MB
        self.system_state.last_balance_used["3"] = 800 * MB
        dom3.mem_used = 1101 * MB
        self.assertTrue(self.postpone())

    def test_004_aborted_balance_continued_later(self):
        # domain 3 does not give memory back, so do_balance() stops waiting
        # for it and must schedule the rest of the balance
        self.xen.stuck.add("3")
        self.set_used("3", 400)
        self.set_used("1", 900)
        self.system_state.do_balance()
        due = self.system_state.deferred_balance_time
        self.assertEqual(
            due, self.now + systemstate.MIN_SURPLUS_BALANCE_INTERVAL_S
        )
        self.xen.target_writes.clear()
        self.now = due
        self.system_state.deferred_balance_time = None
        self.system_state.do_balance()
        self.assertIn("1", [domid for domid, _ in self.xen.target_writes])

    def test_010_avail_mem_updated_without_balance(self):
        self.set_used("3", 820)
        self.assertEqual(self.request(), (False, False))
        self.system_state.do_balance()
        self.assertEqual(self.xen.target_writes, [])
        with open(self.avail_mem_file, encoding="ascii") as file:
            self.assertEqual(int(file.read()), self.avail_mem())

    def test_012_avail_mem_correct_after_applied_balance(self):
        # domain 3 shuts down, its memory is given to the others
        del self.xen.mem["3"]
        self.system_state.del_domain("3")
        self.system_state.do_balance()
        self.assertNotEqual(self.xen.target_writes, [])
        with open(self.avail_mem_file, encoding="ascii") as file:
            self.assertEqual(int(file.read()), self.avail_mem())

    def test_013_avail_mem_updated_after_aborted_balance(self):
        self.xen.stuck.add("3")
        self.set_used("3", 400)
        self.set_used("1", 900)
        self.system_state.do_balance()
        self.assertIsNotNone(self.system_state.deferred_balance_time)
        with open(self.avail_mem_file, encoding="ascii") as file:
            self.assertEqual(int(file.read()), self.avail_mem())

    def test_014_avail_mem_not_rewritten_when_unchanged(self):
        self.set_used("3", 820)
        with unittest.mock.patch.object(
            os, "replace", wraps=os.replace
        ) as replace:
            self.system_state.do_balance()
            self.system_state.do_balance()
        self.assertEqual(replace.call_count, 1)
        with open(self.avail_mem_file, encoding="ascii") as file:
            self.assertEqual(int(file.read()), self.avail_mem())

    def test_011_avail_mem_updated_when_balance_postponed(self):
        self.set_used("1", 500)
        self.system_state.do_balance()
        self.xen.target_writes.clear()
        self.now += 1
        self.set_used("1", 300)
        self.system_state.do_balance()
        self.assertEqual(self.xen.target_writes, [])
        with open(self.avail_mem_file, encoding="ascii") as file:
            self.assertEqual(int(file.read()), self.avail_mem())

    def test_015_raised_maxmem_balanced_at_once(self):
        # qube 3 uses memory hotplug, its maxmem is 1200 MiB and it got that
        self.xen.hotplug_max["3"] = 1200 * MB
        self.set_used("3", 600)
        self.system_state.do_balance()
        self.assertEqual(self.system_state.dom_dict["3"].last_target, 1200 * MB)
        self.xen.target_writes.clear()
        self.now += 1
        # qubesd raises its maxmem while it runs (qvm-prefs maxmem): it gets
        # its new share at once, not after the rate limit interval
        self.xen.hotplug_max["3"] = 4000 * MB
        self.assertEqual(self.request(), (True, False))
        self.system_state.do_balance()
        self.assertGreater(
            self.system_state.dom_dict["3"].last_target, 1200 * MB
        )
        self.assertIsNone(self.system_state.deferred_balance_time)

    def test_016_raised_maxmem_bypasses_rate_limit_once(self):
        self.xen.hotplug_max["3"] = 1200 * MB
        self.set_used("3", 600)
        self.system_state.do_balance()
        self.now += 1
        self.xen.hotplug_max["3"] = 4000 * MB
        self.system_state.do_balance()
        self.assertGreater(
            self.system_state.dom_dict["3"].last_target, 1200 * MB
        )
        self.xen.target_writes.clear()
        # the next change, without a further raise, is rate limited again
        self.now += 1
        self.set_used("3", 700)
        self.assertEqual(self.request(), (True, False))
        self.system_state.do_balance()
        self.assertEqual(self.xen.target_writes, [])
        self.assertIsNotNone(self.system_state.deferred_balance_time)

    def test_017_unchanged_or_lowered_maxmem_rate_limited(self):
        self.xen.hotplug_max["3"] = 1200 * MB
        self.set_used("3", 600)
        self.system_state.do_balance()
        self.xen.target_writes.clear()
        # qube 3 stays at its maximum: rewriting the same maximum or a lower
        # one does not end the rate limit for a surplus-only change ...
        self.set_used("1", 200)
        self.assertEqual(self.request(), (True, False))
        for mem_max in (1200, 1000):
            self.now += 1
            self.xen.hotplug_max["3"] = mem_max * MB
            self.system_state.do_balance()
            self.assertEqual(self.xen.target_writes, [])
        # ... a raise does
        self.now += 1
        self.xen.hotplug_max["3"] = 4000 * MB
        self.system_state.do_balance()
        self.assertGreater(
            self.system_state.dom_dict["3"].last_target, 1200 * MB
        )

    def test_018_raise_for_qube_below_maxmem_rate_limited(self):
        self.xen.hotplug_max["2"] = 4000 * MB
        self.xen.hotplug_max["3"] = 1200 * MB
        self.set_used("3", 600)
        self.system_state.do_balance()
        self.xen.target_writes.clear()
        self.now += 1
        # qube 2 got less than its maximum, so a raise holds nothing back:
        # a surplus-only change stays rate limited ...
        self.assertLess(self.system_state.dom_dict["2"].last_target, 4000 * MB)
        self.xen.hotplug_max["2"] = 8000 * MB
        self.set_used("1", 200)
        self.assertEqual(self.request(), (True, False))
        self.system_state.do_balance()
        self.assertEqual(self.xen.target_writes, [])
        # ... unlike a raise for qube 3, which sat at its maximum
        self.now += 1
        self.xen.hotplug_max["3"] = 4000 * MB
        self.system_state.do_balance()
        self.assertGreater(
            self.system_state.dom_dict["3"].last_target, 1200 * MB
        )

    def test_019_del_domain_drops_last_balance_max(self):
        self.xen.hotplug_max["3"] = 1200 * MB
        self.set_used("3", 600)
        self.system_state.do_balance()
        self.assertIn("3", self.system_state.last_balance_max)
        del self.xen.mem["3"]
        del self.xen.hotplug_max["3"]
        self.system_state.del_domain("3")
        self.assertNotIn("3", self.system_state.last_balance_max)
        # Reusing domid 3 with a larger maxmem gets one first-report balance,
        # then normal rate limiting (no stale 1200 MiB maximum left behind).
        self.xen.add_domain("3", 400 * MB, 4000 * MB)
        self.xen.hotplug_max["3"] = 4000 * MB
        self.system_state.add_domain("3")
        self.set_used("3", 400)
        self.system_state.do_balance()
        self.xen.target_writes.clear()
        self.now += 1
        self.set_used("3", 500)
        self.assertEqual(self.request(), (True, False))
        self.system_state.do_balance()
        self.assertEqual(self.xen.target_writes, [])

    def test_020_raised_maxmem_after_balloon_borrow_balanced_at_once(self):
        self.xen.hotplug_max["3"] = 1200 * MB
        self.set_used("3", 600)
        self.system_state.do_balance()
        self.assertEqual(self.system_state.dom_dict["3"].last_target, 1200 * MB)
        self.now += 1
        # Starting another qube borrows a little from qube 3, pulling
        # last_target below 1200 MiB even though 1200 MiB still caps its share.
        self.assertTrue(self.system_state.do_balloon(450 * MB))
        self.assertLess(self.system_state.dom_dict["3"].last_target, 1200 * MB)
        self.xen.target_writes.clear()
        self.now += 0.5
        self.xen.hotplug_max["3"] = 4000 * MB
        self.set_used("3", 650)
        self.assertEqual(self.request(), (True, False))
        self.system_state.do_balance()
        self.assertGreater(
            self.system_state.dom_dict["3"].last_target, 1200 * MB
        )

    def test_021_insignificant_maxmem_raise_skipped_and_kept_armed(self):
        # Qube 3 sits just below its uncapped share, so raising maxmem moves
        # less than MIN_TOTAL_MEMORY_TRANSFER and is skipped ...
        self.xen.hotplug_max["3"] = 2050 * MB
        self.system_state.do_balance()
        self.assertEqual(self.system_state.dom_dict["3"].last_target, 2050 * MB)
        self.xen.target_writes.clear()
        self.now += 1
        self.xen.hotplug_max["3"] = 4000 * MB
        self.assertEqual(self.request(), (False, False))
        self.system_state.do_balance()
        self.assertEqual(self.xen.target_writes, [])
        # ... and because the skipped balance did not overwrite
        # last_balance_max, a modest growth (< 300 MiB) 1 s later balances
        # at once instead of waiting for the 5 s timer.
        self.now += 1
        self.set_used("3", 950)
        self.assertEqual(self.request(), (True, False))
        self.system_state.do_balance()
        self.assertGreater(
            self.system_state.dom_dict["3"].last_target, 2050 * MB
        )

    def test_022_qube_being_destroyed_is_not_a_raised_maxmem(self):
        self.xen.hotplug_max["3"] = 1200 * MB
        self.set_used("3", 600)
        self.system_state.do_balance()
        self.xen.target_writes.clear()
        self.now += 1
        # libxl pauses a qube and removes its xenstore keys before it destroys
        # it; until qmemmand drops the domain, its maximum reads as all memory
        self.xen.paused.add("3")
        del self.xen.hotplug_max["3"]
        del self.xen.mem_max["3"]
        self.set_used("1", 200)
        self.assertEqual(self.request(), (True, False))
        self.assertEqual(
            self.system_state.dom_dict["3"].mem_max,
            self.system_state.all_phys_mem,
        )
        # that is not a raise: a surplus-only change stays rate limited
        self.system_state.do_balance()
        self.assertEqual(self.xen.target_writes, [])

    def test_023_maxmem_raised_during_a_balance_is_not_missed(self):
        self.xen.hotplug_max["3"] = 1200 * MB
        self.set_used("3", 600)
        self.system_state.do_balance()
        self.now += 60
        set_target = self.xen.domain_set_target_mem

        def set_target_and_raise(domid, target_kb):
            # qubesd raises the maxmem of qube 3 while this balance runs
            self.xen.hotplug_max["3"] = 4000 * MB
            set_target(domid, target_kb)

        self.xen.domain_set_target_mem = set_target_and_raise
        self.set_used("1", 500)
        self.system_state.do_balance()
        self.xen.domain_set_target_mem = set_target
        self.assertEqual(self.system_state.dom_dict["3"].last_target, 1200 * MB)
        # that balance still used the old maximum: the next one must not wait
        self.now += 1
        self.system_state.do_balance()
        self.assertGreater(
            self.system_state.dom_dict["3"].last_target, 1200 * MB
        )


class TC_30_Qmemmand_deferred_balance(qubes.tests.QubesTestCase):
    def setUp(self):
        super().setUp()
        self.now = 1000.0
        self.system_state = unittest.mock.Mock(deferred_balance_time=None)
        self.timer_class = unittest.mock.Mock()
        fake_time = unittest.mock.Mock()
        fake_time.monotonic.side_effect = lambda: self.now
        for patch in (
            unittest.mock.patch.object(
                qmemmand, "system_state", self.system_state
            ),
            unittest.mock.patch.object(
                qmemmand.threading, "Timer", self.timer_class
            ),
            unittest.mock.patch.object(qmemmand, "time", fake_time),
            unittest.mock.patch.object(
                qmemmand, "deferred_balance_timer", None
            ),
            unittest.mock.patch.object(
                qmemmand, "force_refresh_domain_list", False
            ),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def test_000_timer_started_once(self):
        self.system_state.deferred_balance_time = self.now + 3
        with qmemmand.GLOBAL_LOCK:
            qmemmand.schedule_deferred_balance()
            qmemmand.schedule_deferred_balance()
        self.timer_class.assert_called_once_with(3.0, qmemmand.deferred_balance)
        self.timer_class.return_value.start.assert_called_once_with()

    def test_005_deferred_balance_survives_failed_domain_list_check(self):
        qmemmand.force_refresh_domain_list = True
        self.system_state.has_unknown_domains.side_effect = OSError("xc")
        self.system_state.deferred_balance_time = self.now
        qmemmand.deferred_balance()
        self.assertFalse(qmemmand.GLOBAL_LOCK.locked())
        self.system_state.do_balance.assert_not_called()
        # retried after the interval, not at once
        interval = systemstate.MIN_SURPLUS_BALANCE_INTERVAL_S
        self.assertEqual(
            self.system_state.deferred_balance_time, self.now + interval
        )
        self.timer_class.assert_called_once_with(
            interval, qmemmand.deferred_balance
        )

    def test_004_timer_start_failure_is_not_fatal(self):
        self.timer_class.return_value.start.side_effect = [
            RuntimeError("can't start new thread"),
            None,
        ]
        self.system_state.deferred_balance_time = self.now + 3
        with qmemmand.GLOBAL_LOCK:
            with self.assertRaises(RuntimeError):
                qmemmand.schedule_deferred_balance()
            self.assertIsNone(qmemmand.deferred_balance_timer)
            # the next call (e.g. after the next meminfo update) retries
            qmemmand.schedule_deferred_balance()
        self.assertEqual(self.timer_class.return_value.start.call_count, 2)
        self.assertIsNotNone(qmemmand.deferred_balance_timer)

    def test_001_deferred_balance(self):
        self.system_state.deferred_balance_time = self.now
        qmemmand.deferred_balance()
        self.system_state.do_balance.assert_called_once_with()
        self.assertIsNone(self.system_state.deferred_balance_time)
        self.timer_class.assert_not_called()

    def test_002_deferred_balance_waits_for_domain_list_refresh(self):
        qmemmand.force_refresh_domain_list = True
        self.system_state.has_unknown_domains.return_value = True
        self.system_state.deferred_balance_time = self.now
        qmemmand.deferred_balance()
        self.system_state.do_balance.assert_not_called()
        interval = systemstate.MIN_SURPLUS_BALANCE_INTERVAL_S
        self.assertEqual(
            self.system_state.deferred_balance_time, self.now + interval
        )
        self.timer_class.assert_called_once_with(
            interval, qmemmand.deferred_balance
        )

    def test_003_deferred_balance_clears_stale_refresh_flag(self):
        # no domain unknown to XSWatcher: nothing to wait for
        qmemmand.force_refresh_domain_list = True
        self.system_state.has_unknown_domains.return_value = False
        self.system_state.deferred_balance_time = self.now
        qmemmand.deferred_balance()
        self.system_state.do_balance.assert_called_once_with()
        self.assertFalse(qmemmand.force_refresh_domain_list)

    def test_010_meminfo_change_schedules_deferred_balance(self):
        watcher = qmemmand.XSWatcher.__new__(qmemmand.XSWatcher)
        watcher.log = unittest.mock.Mock()
        watcher.handle = unittest.mock.Mock()
        watcher.handle.read.return_value = b"409600"
        watcher.watch_token_dict = {"3": None}

        def refresh_meminfo(_domid, _meminfo):
            self.system_state.deferred_balance_time = self.now + 5

        self.system_state.refresh_meminfo.side_effect = refresh_meminfo
        watcher.meminfo_changed("3")
        self.system_state.refresh_meminfo.assert_called_once_with(
            "3", b"409600"
        )
        self.timer_class.assert_called_once_with(5.0, qmemmand.deferred_balance)

    def test_020_domain_list_refresh_only_after_memory_for_new_domain(self):
        for request, result, refresh in (
            (b"2:0", True, False),  # set_mem() for a preloaded disposable
            (b"104857600", False, False),  # request_mem() failed
            (b"104857600", True, True),  # memory to start a new domain
        ):
            qmemmand.force_refresh_domain_list = False
            self.system_state.do_balloon.return_value = result
            self.system_state.do_balloon_dom.return_value = result
            handler = qmemmand.QMemmanReqHandler.__new__(
                qmemmand.QMemmanReqHandler
            )
            handler.request = FakeRequest(request)
            handler.handle()
            self.assertEqual(
                qmemmand.force_refresh_domain_list, refresh, request
            )


class FakeWatchHandle:
    """xen.lowlevel.xs.xs replacement for XSWatcher"""

    def __init__(self, xen):
        self.xen = xen
        self.meminfo = {}

    def ls(self, _transaction, path):
        assert path == "/local/domain"
        return list(self.xen.mem)

    def read(self, _transaction, path):
        domid, key = path.split("/")[3], path.split("/")[-1]
        if domid not in self.xen.mem:
            return None
        if key == "domid":
            return domid.encode()
        if key == "meminfo":
            return self.meminfo.get(domid)
        return None

    def watch(self, path, token):
        pass

    def unwatch(self, path, token):
        pass


class FakeRequest:
    """qmemman.sock connection: the client sends requests, then disconnects"""

    def __init__(self, *requests):
        self.requests = list(requests)
        self.responses = []

    def recv(self, _size):
        return self.requests.pop(0) if self.requests else b""

    def send(self, data):
        self.responses.append(data)


class TC_40_Qmemmand_balance(qubes.tests.QubesTestCase):
    """qmemmand with a real SystemState, fake Xen, fake clock, manual timer"""

    def setUp(self):
        super().setUp()
        self.now = 1000.0
        self.timers = []
        test = self

        class Timer:
            def __init__(self, interval, function):
                self.due = test.now + interval
                self.function = function
                self.daemon = False

            def start(self):
                test.timers.append(self)

        fake_time = unittest.mock.Mock()
        fake_time.monotonic.side_effect = lambda: self.now
        fake_time.sleep.side_effect = self.sleep
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        self.xen = FakeXen(16384 * MB)
        self.system_state = systemstate.SystemState()
        self.system_state.xc = self.system_state.xs = self.xen
        self.system_state.all_phys_mem = 16384 * MB
        for patch in (
            unittest.mock.patch.object(systemstate, "time", fake_time),
            unittest.mock.patch.object(qmemmand, "time", fake_time),
            unittest.mock.patch.object(qmemmand.threading, "Timer", Timer),
            unittest.mock.patch.object(
                qmemmand, "system_state", self.system_state
            ),
            unittest.mock.patch.object(
                qmemmand, "deferred_balance_timer", None
            ),
            unittest.mock.patch.object(
                qmemmand, "force_refresh_domain_list", False
            ),
            unittest.mock.patch.object(
                qubes.config,
                "qmemman_avail_mem_file",
                os.path.join(tmpdir.name, "qmemman-avail-mem"),
            ),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.watcher = qmemmand.XSWatcher.__new__(qmemmand.XSWatcher)
        self.watcher.log = unittest.mock.Mock()
        self.watcher.handle = FakeWatchHandle(self.xen)
        self.watcher.watch_token_dict = {}
        for domid, mem_max in (("0", 4096), ("1", 16000), ("2", 16000)):
            self.xen.add_domain(domid, 1024 * MB, mem_max * MB)
        self.watcher.domain_list_changed()
        for domid, mem_used in (("0", 1024), ("1", 600), ("2", 600)):
            self.meminfo(domid, mem_used)
        self.run_timers(self.now + 60)
        self.xen.target_writes.clear()

    def sleep(self, seconds):
        self.now += seconds

    def meminfo(self, domid, mem_used):
        self.watcher.handle.meminfo[domid] = str(mem_used * 1024).encode()
        self.watcher.meminfo_changed(domid)

    def request(self, *requests):
        handler = qmemmand.QMemmanReqHandler.__new__(qmemmand.QMemmanReqHandler)
        handler.request = FakeRequest(*requests)
        handler.handle()
        return handler.request.responses

    def run_timers(self, until):
        runs = 0
        while self.timers and min(t.due for t in self.timers) <= until:
            # A timer re-armed without its due time moving on would run here
            # forever, and the fake clock's mock would record every call.
            runs += 1
            self.assertLess(runs, 100, "timers keep firing, time does not pass")
            timer = min(self.timers, key=lambda t: t.due)
            self.timers.remove(timer)
            self.now = max(self.now, timer.due)
            timer.function()
        self.now = max(self.now, until)

    def xen_free(self):
        return self.xen.physinfo()["free_memory"] * 1024

    def test_000_freed_memory_assigned_after_set_mem(self):
        # a surplus balance starts a rate limit interval
        self.meminfo("1", 900)
        self.assertNotEqual(self.xen.target_writes, [])
        self.now += 1
        # a preloaded disposable is set to its preferred memory before
        # qubesd pauses it, and later it is killed
        self.assertEqual(self.request(b"2:0"), [b"OK\n"])
        self.now += 1
        del self.xen.mem["2"]
        self.watcher.domain_list_changed()
        self.assertGreater(self.xen_free(), 1024 * MB)
        self.xen.target_writes.clear()
        self.run_timers(self.now + 30)
        # its memory is given to the other qubes after the interval, and
        # no timer keeps running
        self.assertIn("1", [domid for domid, _ in self.xen.target_writes])
        self.assertLess(self.xen_free(), 200 * MB)
        self.assertEqual(self.timers, [])

    def test_001_stale_refresh_flag_after_failed_start(self):
        self.meminfo("1", 900)
        self.now += 1
        self.meminfo("1", 600)
        self.assertEqual(self.xen.target_writes[-1][0], "1")
        self.xen.target_writes.clear()
        due = self.system_state.deferred_balance_time
        self.assertIsNotNone(due)
        # qubesd gets memory for a new qube, but fails to create it
        self.assertEqual(self.request(str(500 * MB).encode()), [b"OK\n"])
        self.assertTrue(qmemmand.force_refresh_domain_list)
        self.xen.target_writes.clear()
        self.run_timers(due + 30)
        self.assertIn("1", [domid for domid, _ in self.xen.target_writes])
        self.assertLess(self.xen_free(), 200 * MB)
        self.assertFalse(qmemmand.force_refresh_domain_list)
        self.assertEqual(self.timers, [])

    def test_002_deferred_balance_waits_for_new_domain(self):
        self.meminfo("1", 900)
        self.now += 1
        self.meminfo("1", 600)
        due = self.system_state.deferred_balance_time
        self.assertEqual(self.request(str(500 * MB).encode()), [b"OK\n"])
        # the new qube exists, but XSWatcher did not handle
        # @introduceDomain yet: do not balance without it (#1389)
        self.xen.add_domain("5", 500 * MB, 4000 * MB)
        self.xen.target_writes.clear()
        self.run_timers(due)
        self.assertEqual(self.xen.target_writes, [])
        self.assertTrue(qmemmand.force_refresh_domain_list)
        self.assertNotEqual(self.timers, [])
        # once it is known, the postponed balance runs
        self.watcher.domain_list_changed()
        self.assertFalse(qmemmand.force_refresh_domain_list)
        self.run_timers(self.now + 30)
        self.assertIn("1", [domid for domid, _ in self.xen.target_writes])
        self.assertEqual(self.timers, [])
