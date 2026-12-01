"""Topology, topology-computation view and forwarding view.

The tool deliberately keeps *two* independent views that are only reconciled
by messages:

* ``TopoView`` -- what the routing computation (SPF) knows.  It is built from
  the LSAs a node has accepted and only accepts an undirected link when both
  directed halves are advertised up.
* ``FwdView`` -- what the forwarding plane knows.  It is a snapshot of the
  installed routes (next hop / outgoing interface per destination), so a
  data-plane packet follows whatever was installed last, not what the
  topology currently looks like.

Keeping them apart makes stale-route black holes, half-restored links and
forwarding loops observable instead of hiding them behind "the graph is
consistent" assumptions.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Set, Tuple

Edge = Tuple[str, str]


class ModelError(ValueError):
    """Raised for malformed topology / view operations."""


# ---------------------------------------------------------------------------
# Base topology
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Link:
    """An undirected link with an ordering-independent identifier."""

    u: str
    v: str
    metric: int = 1

    def __post_init__(self) -> None:
        if self.u == self.v:
            raise ModelError(f"self-link on {self.u!r} is not allowed")
        if self.metric < 1:
            raise ModelError(f"link {self.key} metric must be >= 1")

    @property
    def key(self) -> str:
        """Stable, orientation-free name: links are always written a--b."""
        a, b = sorted((self.u, self.v))
        return f"{a}--{b}"

    @property
    def endpoints(self) -> Tuple[str, str]:
        return (self.u, self.v)

    def other(self, node: str) -> str:
        if node == self.u:
            return self.v
        if node == self.v:
            return self.u
        raise ModelError(f"node {node!r} is not an endpoint of {self.key}")


@dataclass
class Topology:
    """Static topology, hierarchical domains and their border routers.

    ``domains`` is a description of the hierarchy:

    * ``backbone`` names the transit domain.  Every other ("leaf") domain has
      exactly one router in the backbone -- that router is the domain border.
    * Leaf domains are otherwise disjoint, and a link always has both
      endpoints in a common domain (a backbone link or a leaf link).
    * With ``domains={}`` the topology is flat: every router computes node
      routes for every other router and no summary routes exist.

    The hierarchy is what makes cross-domain summary routes interesting: a
    border advertises the leaf summary only while its own view still contains
    a path to a non-border leaf router.
    """

    nodes: List[str] = field(default_factory=list)
    links: List[Link] = field(default_factory=list)
    domains: Dict[str, List[str]] = field(default_factory=dict)
    backbone: Optional[str] = None

    def __post_init__(self) -> None:
        seen: Set[str] = set()
        for n in self.nodes:
            if not isinstance(n, str) or not n:
                raise ModelError(f"invalid node name {n!r}")
            if n in seen:
                raise ModelError(f"duplicate node {n!r}")
            seen.add(n)
        if not seen:
            raise ModelError("topology must contain at least one node")
        for link in self.links:
            for ep in link.endpoints:
                if ep not in seen:
                    raise ModelError(f"link {link.key} references unknown node {ep!r}")
        keys = [link.key for link in self.links]
        if len(set(keys)) != len(keys):
            raise ModelError("duplicate link in topology")
        if self.domains:
            self._validate_domains(seen)
        elif self.backbone is not None:
            raise ModelError("backbone given without domains")

    # -- validation --------------------------------------------------------

    def _validate_domains(self, nodes: Set[str]) -> None:
        if self.backbone is None:
            raise ModelError("hierarchical topology requires backbone=<domain name>")
        if self.backbone not in self.domains:
            raise ModelError(f"backbone {self.backbone!r} is not a domain")
        for domain, members in self.domains.items():
            if not isinstance(domain, str) or not domain:
                raise ModelError(f"invalid domain name {domain!r}")
            unknown = [m for m in members if m not in nodes]
            if unknown:
                raise ModelError(f"domain {domain!r} references unknown nodes {unknown}")
            if len(set(members)) != len(members):
                raise ModelError(f"domain {domain!r} lists a node twice")
        covered: Dict[str, List[str]] = {n: [] for n in nodes}
        for domain, members in self.domains.items():
            for m in members:
                covered[m].append(domain)
        missing = [n for n, ds in covered.items() if not ds]
        if missing:
            raise ModelError(f"nodes without a domain: {missing}")
        leaves = [d for d in self.domains if d != self.backbone]
        if not leaves:
            raise ModelError("hierarchical topology needs at least one leaf domain")
        for n, ds in covered.items():
            leaf_ds = [d for d in ds if d != self.backbone]
            if len(leaf_ds) > 1:
                raise ModelError(
                    f"node {n!r} is in several leaf domains {leaf_ds}; "
                    "keep one border per leaf for this teaching model"
                )
        for leaf in leaves:
            members = set(self.domains[leaf])
            borders = members & set(self.domains[self.backbone])
            if len(borders) != 1:
                raise ModelError(
                    f"leaf {leaf!r} must intersect the backbone in exactly one "
                    f"border router, found {sorted(borders)}"
                )
            if len(members - borders) < 1:
                raise ModelError(f"leaf {leaf!r} has no non-border router")
        # Links must stay inside one domain so scopes are well defined.
        for link in self.links:
            u, v = link.endpoints
            shared = set(covered[u]) & set(covered[v])
            if not shared:
                raise ModelError(
                    f"link {link.key} crosses domains ({covered[u]} vs {covered[v]})"
                )

    # -- helpers -----------------------------------------------------------

    def node_set(self) -> Set[str]:
        return set(self.nodes)

    def links_of(self, node: str) -> List[Link]:
        return [link for link in self.links if node in link.endpoints]

    def neighbors(self, node: str) -> List[str]:
        return sorted(link.other(node) for link in self.links_of(node))

    def link_between(self, a: str, b: str) -> Optional[Link]:
        if a == b:
            return None
        for link in self.links:
            if {link.u, link.v} == {a, b}:
                return link
        return None

    def domains_of(self, node: str) -> List[str]:
        return sorted(d for d, members in self.domains.items() if node in members)

    def border_of(self, leaf: str) -> str:
        if not self.domains:
            raise ModelError("flat topology has no domain borders")
        if leaf == self.backbone:
            raise ModelError(f"{leaf!r} is the backbone, not a leaf")
        borders = set(self.domains[leaf]) & set(self.domains[self.backbone])
        return next(iter(borders))

    def leaf_domains(self) -> List[str]:
        return sorted(d for d in self.domains if d != self.backbone)

    def leaf_of(self, node: str) -> Optional[str]:
        leaves = [d for d in self.leaf_domains() if node in self.domains[d]]
        if len(leaves) > 1:
            raise ModelError(f"node {node!r} belongs to several leaves")
        return leaves[0] if leaves else None

    def in_backbone(self, node: str) -> bool:
        return bool(self.domains) and node in self.domains[self.backbone]

    def is_border(self, node: str) -> bool:
        if not self.domains:
            return False
        return self.in_backbone(node) and any(
            node in self.domains[leaf] for leaf in self.leaf_domains()
        )

    def scope_nodes(self, scope: str) -> Set[str]:
        if not self.domains:
            if scope != "@flat":
                raise ModelError(f"flat topology only has scope '@flat', not {scope!r}")
            return self.node_set()
        if scope == "bkb":
            if self.backbone is None:
                raise ModelError("no backbone scope")
            return set(self.domains[self.backbone])
        if scope.startswith("leaf:"):
            leaf = scope[len("leaf:") :]
            if leaf not in self.leaf_domains():
                raise ModelError(f"unknown leaf scope {leaf!r}")
            return set(self.domains[leaf])
        raise ModelError(f"unknown scope {scope!r}")

    def scope_links(self, scope: str) -> List[Link]:
        members = self.scope_nodes(scope)
        return [l for l in self.links if set(l.endpoints) <= members]

    def scopes_of(self, node: str) -> List[str]:
        if not self.domains:
            return ["@flat"]
        out: List[str] = []
        leaf = self.leaf_of(node)
        if leaf is not None:
            out.append(f"leaf:{leaf}")
        if self.in_backbone(node):
            out.append("bkb")
        return out

    # -- shortest paths ----------------------------------------------------

    def _adjacency(self, links: Optional[Iterable[Link]] = None) -> Dict[str, List[Tuple[str, int]]]:
        adj: Dict[str, List[Tuple[str, int]]] = {n: [] for n in self.nodes}
        for link in self.links if links is None else links:
            adj[link.u].append((link.v, link.metric))
            adj[link.v].append((link.u, link.metric))
        return adj

    def dist_from(self, source: str, links: Optional[Iterable[Link]] = None) -> Dict[str, int]:
        """Dijkstra distances; unreachable nodes are absent from the result."""
        if source not in self.node_set():
            raise ModelError(f"unknown source {source!r}")
        adj = self._adjacency(links)
        dist: Dict[str, int] = {source: 0}
        settled: Set[str] = set()
        while len(settled) < len(adj):
            frontier = [(d, n) for n, d in dist.items() if n not in settled]
            if not frontier:
                break
            d, u = min(frontier, key=lambda pair: (pair[0], pair[1]))
            settled.add(u)
            for v, w in adj[u]:
                nd = d + w
                if nd < dist.get(v, 1 << 60):
                    dist[v] = nd
        return dist

    def shortest_paths(
        self,
        source: str,
        target: str,
        links: Optional[Iterable[Link]] = None,
    ) -> List[List[str]]:
        """All minimum-metric paths source -> target (simple paths)."""
        if source == target:
            return [[source]]
        link_list = list(self.links if links is None else links)
        dist = self.dist_from(source, link_list)
        if target not in dist:
            return []
        adj = self._adjacency(link_list)
        all_paths: List[List[str]] = []

        def walk(node: str, path: List[str]) -> None:
            if node == target:
                all_paths.append(path[:])
                return
            for nxt, w in adj[node]:
                if dist[node] + w == dist[nxt]:
                    if nxt in path:  # metrics >= 1, so cannot happen; be safe
                        continue
                    path.append(nxt)
                    walk(nxt, path)
                    path.pop()

        walk(source, [source])
        return all_paths

    def path_metric(self, path: Iterable[str]) -> int:
        nodes = list(path)
        total = 0
        for a, b in zip(nodes, nodes[1:]):
            link = self.link_between(a, b)
            if link is None:
                raise ModelError(f"path uses non-existent link {a!r}-{b!r}")
            total += link.metric
        return total

    def is_connected(self) -> bool:
        return len(self.dist_from(self.nodes[0])) == len(self.nodes)

    def summarize(self) -> str:
        parts = [f"{len(self.nodes)} nodes, {len(self.links)} links"]
        if self.domains:
            parts.append(f"backbone={self.backbone}")
            parts.append(
                "domains: "
                + ", ".join(f"{d}[{len(m)}]" for d, m in sorted(self.domains.items()))
            )
        return "; ".join(parts)


# ---------------------------------------------------------------------------
# Topology computation view
# ---------------------------------------------------------------------------


class TopoView:
    """What one node's SPF calculation sees.

    It is intentionally *not* a copy of ``Topology``.  It is rebuilt from the
    directed halves the control plane currently believes, and an undirected
    link becomes usable only when both directions are present.
    """

    def __init__(self, nodes: Iterable[str]) -> None:
        self.nodes: Set[str] = set(nodes)
        self.edges: Set[Edge] = set()

    @classmethod
    def from_topology(cls, topo: Topology) -> "TopoView":
        view = cls(topo.node_set())
        for link in topo.links:
            view.edges.add((link.u, link.v))
            view.edges.add((link.v, link.u))
        return view

    def set_edge(self, a: str, b: str, present: bool) -> None:
        if a not in self.nodes or b not in self.nodes:
            raise ModelError(f"edge endpoint outside view: {a!r}-{b!r}")
        edge = (a, b)
        if present:
            self.edges.add(edge)
        else:
            self.edges.discard(edge)

    def is_usable(self, a: str, b: str) -> bool:
        """A half is usable only when the opposite half is also advertised up.

        This two-way agreement is what keeps a half-restored link out of the
        SPF graph, even when one endpoint has already advertised its half.
        """
        return (a, b) in self.edges and (b, a) in self.edges

    def usable_edges(self) -> List[Edge]:
        return sorted(e for e in self.edges if self.is_usable(*e))

    def half_edges(self) -> List[Edge]:
        return sorted(e for e in self.edges if not self.is_usable(*e))

    def to_topology(self, topo: Topology, scope: Optional[str] = None) -> Topology:
        """Materialize the current belief as a graph for SPF.

        Half-restored links are left out, so the SPF result is genuinely
        different from the static topology.  ``scope`` restricts the graph to
        one domain (used for intra-area routes and summary reachability).
        """
        # usable_edges lists both halves; collapse them into one undirected link.
        links = []
        for a, b in self.usable_edges():
            if a > b:
                continue
            base = topo.link_between(a, b)
            if base is not None:
                links.append(Link(a, b, metric=base.metric))
        nodes = sorted(self.nodes)
        if scope is not None:
            nodes = sorted(topo.scope_nodes(scope))
            allowed = set(nodes)
            links = [l for l in links if set(l.endpoints) <= allowed]
        # A scoped graph is a plain graph: domain metadata is irrelevant to
        # SPF and keeping it would make the scope look like a full hierarchy.
        return Topology(nodes, links)


# ---------------------------------------------------------------------------
# Forwarding view
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FwdEntry:
    """One installed forwarding entry (unreachable => the key is absent)."""

    destination: str
    next_hop: str
    out_link: str

    def label(self) -> str:
        return f"{self.destination}:via {self.next_hop} ({self.out_link})"


class FwdView:
    """A snapshot of installed forwarding state (RIB -> FIB) for one node."""

    def __init__(self, node: str) -> None:
        self.node = node
        self.table: Dict[str, FwdEntry] = {}

    def __eq__(self, other: object) -> bool:
        return isinstance(other, FwdView) and self.table == other.table

    def __hash__(self) -> int:
        return hash((self.node, tuple(sorted(self.table.items()))))

    def install(self, key: str, next_hop: str, out_link: str) -> None:
        self.table[key] = FwdEntry(key, next_hop, out_link)

    def withdraw(self, key: str) -> None:
        self.table.pop(key, None)

    def entry(self, key: str) -> Optional[FwdEntry]:
        return self.table.get(key)

    def copy(self) -> "FwdView":
        out = FwdView(self.node)
        out.table = dict(self.table)
        return out

    def describe(self) -> str:
        if not self.table:
            return f"[{self.node}] (empty)"
        rows = [self.table[k].label() for k in sorted(self.table)]
        return f"[{self.node}] " + "; ".join(rows)
