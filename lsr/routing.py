"""Per-node route computation.

Two views are kept apart on purpose:

* ``TopoView`` (control plane) is the LSDB projection.  SPF only runs over it,
  and an undirected link is usable only when both directed halves are known
  to be up.
* ``FwdView`` (data plane) is the installed prefix table.  Forwarding never
  reads the topology; it reads whatever was installed last.

Cross-domain routes are summaries.  A summary is installed only when the
originating border advertises the leaf *and* the computing router's own view
still has a usable path to that border, so a summary cannot outlive the
reachability that produced it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from .model import ModelError, Topology, TopoView

SUMMARY_SUFFIX = "(summary)"
DEFAULT_PREFIX = "default"
SummaryAds = Dict[Tuple[str, str], bool]  # (border, leaf | "@default") -> advertised
DEFAULT_KEY = "@default"


@dataclass(frozen=True)
class Route:
    prefix: str
    kind: str  # "local" | "node" | "summary"
    scope: str
    cost: int
    next_hop: Optional[str]
    out_link: Optional[str]
    via: Optional[str] = None  # summary: the advertising border

    def identity(self) -> Tuple[str, str, Optional[str], Optional[str]]:
        return (self.prefix, self.kind, self.next_hop, self.via)


def node_prefix(node: str) -> str:
    return f"{node}/32"


def summary_prefix(leaf: str) -> str:
    return f"{leaf}{SUMMARY_SUFFIX}"


def prefix_kind(prefix: str) -> str:
    return "summary" if prefix.endswith(SUMMARY_SUFFIX) else "node"


def first_hop(graph: Topology, source: str, target: str) -> Optional[str]:
    """Deterministic first hop of a shortest path (lexicographic tie-break)."""
    if source == target:
        return None
    paths = graph.shortest_paths(source, target)
    if not paths:
        return None
    return sorted(paths)[0][1]


def compute_rib(
    node: str,
    topo: Topology,
    view: TopoView,
    summary_ads: SummaryAds,
) -> Dict[str, Route]:
    """Compute the route table ``node`` installs from its own view."""
    if node not in view.nodes:
        raise ModelError(f"node {node!r} not in view")
    routes: Dict[str, Route] = {
        node_prefix(node): Route(node_prefix(node), "local", "@local", 0, None, None)
    }

    if not topo.domains:
        graph = view.to_topology(topo)
        for target, cost in graph.dist_from(node).items():
            if target == node:
                continue
            hop = first_hop(graph, node, target)
            routes[node_prefix(target)] = Route(
                node_prefix(target),
                "node",
                "@flat",
                cost,
                hop,
                f"{node}->{hop}" if hop else None,
            )
        return routes

    # ---- intra-scope node routes ----------------------------------------
    own_areas: List[str] = []
    own_leaf = topo.leaf_of(node)
    if own_leaf is not None:
        own_areas.append(f"leaf:{own_leaf}")
    if topo.in_backbone(node):
        own_areas.append("bkb")
    for area in own_areas:
        graph = view.to_topology(topo, area)
        if node not in graph.node_set():
            continue
        for target, cost in graph.dist_from(node).items():
            if target == node:
                continue
            prefix = node_prefix(target)
            old = routes.get(prefix)
            if old is not None and old.cost <= cost:
                continue
            hop = first_hop(graph, node, target)
            routes[prefix] = Route(
                prefix, "node", area, cost, hop, f"{node}->{hop}" if hop else None
            )

    # ---- inter-area summaries -------------------------------------------
    full = view.to_topology(topo)
    full_dist = full.dist_from(node)
    for leaf in topo.leaf_domains():
        if leaf == own_leaf:
            continue  # intra-area node routes cover the local leaf
        border = topo.border_of(leaf)
        if not summary_ads.get((border, leaf), False):
            continue
        if border not in full_dist:
            continue  # advertised, but this router has no usable path to it
        hop = first_hop(full, node, border)
        if hop is None:
            continue
        routes[summary_prefix(leaf)] = Route(
            summary_prefix(leaf),
            "summary",
            "summary",
            full_dist[border],
            hop,
            f"{node}->{hop}",
            via=border,
        )

    # ---- leaf routers get an inter-area default towards the backbone -----
    # This mirrors an OSPF ABR injecting a default summary into a stub area.
    # A leaf router uses it for every destination outside its own leaf; the
    # border then forwards by its more specific backbone routes.
    if own_leaf is not None:
        border = topo.border_of(own_leaf)
        if summary_ads.get((border, DEFAULT_KEY), False) and border in full_dist:
            hop = first_hop(full, node, border)
            if hop is not None:
                routes[DEFAULT_PREFIX] = Route(
                    DEFAULT_PREFIX,
                    "summary",
                    "summary",
                    full_dist[border],
                    hop,
                    f"{node}->{hop}",
                    via=border,
                )
    return routes


def default_reachability(
    topo: Topology, border: str, view: TopoView
) -> List[str]:
    """Backbone routers the border can reach (drives the default advertisement)."""
    graph = view.to_topology(topo, "bkb")
    if border not in graph.node_set():
        return []
    dist = graph.dist_from(border)
    return sorted(n for n in dist if n != border)


def summary_reachability(
    topo: Topology, border: str, leaf: str, view: TopoView
) -> List[str]:
    """Non-border members of ``leaf`` the border's own view can currently reach."""
    if leaf not in topo.domains:
        return []
    if border not in topo.domains[leaf]:
        return []
    graph = view.to_topology(topo)
    if border not in graph.node_set():
        return []
    dist = graph.dist_from(border)
    return sorted(m for m in topo.domains[leaf] if m != border and m in dist)
