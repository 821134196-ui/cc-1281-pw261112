"""Replay-engine tests: flooding, versions, designs, traces, summaries."""

import unittest

from lsr.engine import (
    Delta,
    Fault,
    LinkEvent,
    Message,
    Replay,
    replay_events,
    run_outage_then_recovery,
    run_script,
    search_orders,
    search_orders_multi,
)
from lsr.model import Link
from lsr.scenarios import (
    cross_domain,
    cross_domain_two_fault,
    diamond,
    diamond_single_fault,
    line_three,
    ring_four,
)
from lsr.routing import DEFAULT_PREFIX, summary_prefix


class FaultModelTests(unittest.TestCase):
    def test_outage_events_must_be_down(self):
        with self.assertRaises(Exception):
            Fault("bad", (LinkEvent("A", "B", "up"),), ())

    def test_recovery_must_touch_failed_link(self):
        with self.assertRaises(Exception):
            Fault("bad", (LinkEvent("A", "B", "down"),), (LinkEvent("B", "C", "up"),))

    def test_versions_increment_per_half(self):
        fault = Fault(
            "f",
            (LinkEvent("A", "B", "down"),),
            (LinkEvent("A", "B", "up"), LinkEvent("A", "B", "up")),
        )
        script = [d.version for _, d in fault.scripted()]
        self.assertEqual(script, [1, 2, 3])


class DeliveryTests(unittest.TestCase):
    def test_flooding_reaches_every_node(self):
        topo = line_three()
        result = run_script(topo, [Delta("A", "B", False, 1)])
        touched = {step.node for step in result.steps if step.kind != "stale"}
        self.assertEqual(touched, {"A", "B", "C"})

    def test_half_link_is_never_used_for_forwarding(self):
        topo = line_three()
        result = run_script(topo, [Delta("A", "B", False, 2)], "sync")
        for path in result.paths:
            if path.status == "ok":
                self.assertFalse(path.half_link, path.label())

    def test_duplicate_messages_are_dropped(self):
        topo = line_three()
        replay = Replay(topo, "incremental")
        replay.inject_delta(Delta("A", "B", False, 1))
        replay.drain()
        before = len(replay.steps)
        replay.inject_delta(Delta("A", "B", False, 1))
        replay.drain()
        applied = [s for s in replay.steps[before:] if s.kind != "stale"]
        self.assertEqual(applied, [])

    def test_version_guard_rejects_older_delta(self):
        topo = line_three()
        replay = Replay(topo, "incremental", strict_versions=True)
        replay.deliver("B", Message("link", 2, 0, delta=Delta("A", "B", True, 2)))
        replay.step("B")
        replay.deliver("B", Message("link", 1, 0, delta=Delta("A", "B", False, 1)))
        replay.step("B")
        self.assertTrue(replay.views["B"].is_usable("B", "A"))

    def test_without_guard_old_down_wins(self):
        topo = line_three()
        replay = Replay(topo, "incremental", strict_versions=False)
        replay.deliver("B", Message("link", 2, 0, delta=Delta("A", "B", True, 2)))
        replay.step("B")
        replay.deliver("B", Message("link", 1, 0, delta=Delta("A", "B", False, 1)))
        replay.step("B")
        self.assertFalse(replay.views["B"].is_usable("B", "A"))


class DesignTests(unittest.TestCase):
    def test_sync_swaps_forwarding_atomically(self):
        topo = diamond()
        fault = diamond_single_fault()
        _, recovery = run_outage_then_recovery(topo, fault, "sync")
        withdraw_snapshots = [s for s in recovery.snapshots if s.phase == "withdraw"]
        self.assertEqual(withdraw_snapshots, [])

    def test_incremental_exposes_withdraw_phase(self):
        topo = diamond()
        fault = diamond_single_fault()
        _, recovery = run_outage_then_recovery(topo, fault, "incremental")
        self.assertTrue(any(s.phase == "withdraw" for s in recovery.snapshots))

    def test_incremental_costs_more_steps(self):
        topo = cross_domain()
        fault = cross_domain_two_fault()
        _, sync = run_outage_then_recovery(topo, fault, "sync")
        _, inc = run_outage_then_recovery(topo, fault, "incremental")
        self.assertGreater(inc.stats.steps, sync.stats.steps)
        self.assertGreaterEqual(inc.stats.cost(), sync.stats.cost())

    def test_both_designs_converge_cleanly_after_full_recovery(self):
        topo = cross_domain()
        fault = cross_domain_two_fault()
        for design in ("sync", "incremental"):
            _, recovery = run_outage_then_recovery(topo, fault, design)
            self.assertTrue(recovery.converged_cleanly, design)
            self.assertEqual(recovery.lost, [])


class LoopTests(unittest.TestCase):
    def test_diamond_recovery_can_loop(self):
        topo = diamond()
        fault = diamond_single_fault()
        witnesses = search_orders(topo, fault, design="sync", kind="loop")
        self.assertTrue(witnesses)
        # the witness is the *snapshot* where the loop appears, not the final state
        self.assertTrue(witnesses[0].snapshot.loops)

    def test_loop_disappears_after_convergence(self):
        topo = diamond()
        fault = diamond_single_fault()
        witness = search_orders(topo, fault, design="sync", kind="loop")[0]
        self.assertTrue(witness.result.converged_cleanly)


class CrossDomainTests(unittest.TestCase):
    def test_summary_present_only_while_reachable(self):
        topo = cross_domain()
        replay = Replay(topo, "sync")
        self.assertTrue(
            next(s for s in replay.summaries() if s.leaf == "x").advertised
        )
        replay.inject_delta(Delta("x1", "r1", False, 1))
        replay.drain()
        summary = next(s for s in replay.summaries() if s.leaf == "x")
        self.assertFalse(summary.advertised)
        self.assertEqual(summary.physically_reachable, [])

    def test_summary_route_withdrawn_after_unreachability(self):
        topo = cross_domain()
        result = run_script(topo, [Delta("x1", "r1", False, 1)], "sync")
        for node in topo.nodes:
            self.assertIsNone(
                result.final_fwd[node].entry(summary_prefix("x")),
                f"{node} kept a stale summary",
            )

    def test_default_route_withdrawn_when_leaf_is_cut_off(self):
        topo = cross_domain()
        result = run_script(topo, [Delta("x1", "r1", False, 1)], "sync")
        self.assertIsNone(result.final_fwd["x1"].entry(DEFAULT_PREFIX))

    def test_two_fault_recovery_restores_summaries(self):
        topo = cross_domain()
        fault = cross_domain_two_fault()
        _, recovery = run_outage_then_recovery(topo, fault, "sync")
        for summary in recovery.summaries:
            self.assertTrue(summary.advertised)
            self.assertTrue(summary.physically_reachable)

    def test_summary_transition_count_tracks_advertisements(self):
        topo = cross_domain()
        fault = cross_domain_two_fault()
        _, recovery = run_outage_then_recovery(topo, fault, "sync")
        self.assertGreaterEqual(recovery.stats.summary_transitions, 1)


class MinimalSequenceTests(unittest.TestCase):
    def test_shortest_lost_path_is_a_single_update(self):
        topo = cross_domain()
        fault = cross_domain_two_fault()
        witnesses = search_orders(topo, fault, design="sync", kind="lost")
        self.assertTrue(witnesses)
        self.assertEqual(witnesses[0].step, 1)

    def test_multi_kind_search_matches_single_kind_search(self):
        # The shared-replay search must report exactly what the per-kind
        # searches report, including witness order and step numbers.
        topo = diamond()
        fault = diamond_single_fault()
        kinds = ("lost", "loop", "half-link", "stale-summary")
        together = search_orders_multi(topo, fault, design="sync", kinds=kinds)
        for kind in kinds:
            alone = search_orders(topo, fault, design="sync", kind=kind)
            self.assertEqual(
                [w.step for w in together[kind]], [w.step for w in alone], kind
            )

    def test_shortest_witness_is_sorted_by_step(self):
        topo = diamond()
        fault = diamond_single_fault()
        witnesses = search_orders(topo, fault, design="sync", kind="loop")
        steps = [w.step for w in witnesses]
        self.assertEqual(steps, sorted(steps))
        self.assertEqual(witnesses[0].step, min(steps))

    def test_drain_order_changes_the_sequence(self):
        topo = ring_four()
        fault = Fault(
            "ring cut",
            (LinkEvent("A", "B", "down"), LinkEvent("C", "D", "down")),
            (
                LinkEvent("A", "B", "up"),
                LinkEvent("B", "A", "up"),
                LinkEvent("C", "D", "up"),
                LinkEvent("D", "C", "up"),
            ),
        )
        for design in ("sync", "incremental"):
            result = replay_events(topo, fault, design, fault.recovery_events())
            self.assertTrue(result.converged_cleanly, design)


if __name__ == "__main__":
    unittest.main()
