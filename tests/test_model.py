"""Unit tests for the topology model and route computation."""

import unittest

from lsr.model import Link, ModelError, Topology, TopoView
from lsr.routing import (
    DEFAULT_KEY,
    DEFAULT_PREFIX,
    compute_rib,
    summary_prefix,
    summary_reachability,
)
from lsr.scenarios import cross_domain, diamond, line_three, ring_four


class TopologyTests(unittest.TestCase):
    def test_link_key_is_orientation_free(self):
        self.assertEqual(Link("B", "A").key, Link("A", "B").key)

    def test_rejects_self_link(self):
        with self.assertRaises(ModelError):
            Link("A", "A")

    def test_rejects_unknown_endpoint(self):
        with self.assertRaises(ModelError):
            Topology(["A"], [Link("A", "Z")])

    def test_rejects_duplicate_link(self):
        with self.assertRaises(ModelError):
            Topology(["A", "B"], [Link("A", "B"), Link("B", "A")])

    def test_shortest_paths_lists_all_equally_cheap_routes(self):
        topo = diamond()
        # C -> A has two routes: C-D-A (cost 2) and C-B-A (cost 6)
        paths = topo.shortest_paths("C", "A")
        self.assertEqual(paths, [["C", "D", "A"]])

    def test_tie_lists_both_paths(self):
        topo = Topology(
            ["A", "B", "C", "D"],
            [Link("A", "B", 1), Link("A", "D", 1), Link("B", "C", 1), Link("D", "C", 1)],
        )
        self.assertEqual(
            sorted(topo.shortest_paths("A", "C")),
            [["A", "B", "C"], ["A", "D", "C"]],
        )

    def test_unreachable_has_no_path(self):
        topo = Topology(["A", "B", "C"], [Link("A", "B")])
        self.assertEqual(topo.shortest_paths("A", "C"), [])

    def test_hierarchy_requires_single_border_per_leaf(self):
        with self.assertRaises(ModelError):
            Topology(
                ["r1", "r2", "x1"],
                [Link("r1", "r2"), Link("r1", "x1"), Link("r2", "x1")],
                {"bkb": ["r1", "r2"], "x": ["r1", "r2", "x1"]},
                "bkb",
            )

    def test_link_cannot_cross_domains(self):
        with self.assertRaises(ModelError):
            Topology(
                ["r1", "r2", "x1"],
                [Link("r1", "r2"), Link("r2", "x1")],
                {"bkb": ["r1"], "a": ["r2", "x1"]},
                "bkb",
            )


class TopoViewTests(unittest.TestCase):
    def test_half_link_is_not_usable(self):
        view = TopoView({"A", "B"})
        view.set_edge("A", "B", True)
        self.assertFalse(view.is_usable("A", "B"))
        self.assertEqual(view.usable_edges(), [])

    def test_both_halves_make_link_usable(self):
        view = TopoView({"A", "B"})
        view.set_edge("A", "B", True)
        view.set_edge("B", "A", True)
        self.assertTrue(view.is_usable("A", "B"))

    def test_to_topology_drops_half_links(self):
        topo = line_three()
        view = TopoView.from_topology(topo)
        view.set_edge("A", "B", False)
        graph = view.to_topology(topo)
        self.assertIsNone(graph.link_between("A", "B"))
        self.assertIsNotNone(graph.link_between("B", "C"))

    def test_scoped_topology_restricts_nodes_and_links(self):
        topo = cross_domain()
        view = TopoView.from_topology(topo)
        graph = view.to_topology(topo, "leaf:x")
        self.assertEqual(set(graph.nodes), {"r1", "x1", "x2"})
        self.assertEqual(len(graph.links), 2)


class RoutingTests(unittest.TestCase):
    def test_flat_routing_installs_host_prefixes(self):
        topo = ring_four()
        view = TopoView.from_topology(topo)
        rib = compute_rib("A", topo, view, {})
        self.assertIn("C/32", rib)
        self.assertNotIn(DEFAULT_PREFIX, rib)

    def test_leaf_router_gets_default_but_not_backbone_hosts(self):
        topo = cross_domain()
        view = TopoView.from_topology(topo)
        ads = {(topo.border_of("x"), DEFAULT_KEY): True}
        rib = compute_rib("x2", topo, view, ads)
        self.assertIn(DEFAULT_PREFIX, rib)
        self.assertNotIn("r2/32", rib)  # needs a summary, not a host route
        self.assertNotIn(summary_prefix("y"), rib)  # not advertised yet

    def test_summary_requires_border_advertisement(self):
        topo = cross_domain()
        view = TopoView.from_topology(topo)
        rib = compute_rib("r2", topo, view, {})
        self.assertNotIn(summary_prefix("x"), rib)
        rib = compute_rib("r2", topo, view, {("r1", "x"): True})
        self.assertIn(summary_prefix("x"), rib)

    def test_border_does_not_install_summary_for_own_leaf(self):
        topo = cross_domain()
        view = TopoView.from_topology(topo)
        ads = {("r1", "x"): True, ("r2", "y"): True}
        rib = compute_rib("r1", topo, view, ads)
        self.assertNotIn(summary_prefix("x"), rib)
        self.assertIn("x1/32", rib)

    def test_summary_reachability_tracks_view(self):
        topo = cross_domain()
        view = TopoView.from_topology(topo)
        self.assertEqual(summary_reachability(topo, "r1", "x", view), ["x1", "x2"])
        view.set_edge("x1", "r1", False)
        self.assertEqual(summary_reachability(topo, "r1", "x", view), [])


if __name__ == "__main__":
    unittest.main()
