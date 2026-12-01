"""Replay engine: message queues, control/data views, packet traces.

Three state layers
------------------
``physical``
    Ground truth: which directed halves of which links are actually up.  A
    fault or recovery changes this immediately; it is never inferred from
    routing state.  A *bidirectional* link (both halves up) is what routing is
    allowed to use.
``TopoView`` (per node)
    The control-plane view: the LSDB projection built from the link messages
    that node has applied.  SPF only ever sees this.
``FwdView`` (per node)
    The data plane: the installed prefix table.  Forwarding never reads the
    topology, only what was installed last.

Messages
--------
* ``link``    -- one directed half changed state.  Carries a per-half version.
* ``summary`` -- a border's advertisement/withdrawal of one leaf.  Carries a
  monotonic version per (border, leaf).

Both share a per-node inbox, so their interleaving is whatever the driver
chooses.  A node drops a message older than the newest version it has already
applied (``strict_versions``), which is what prevents a delayed copy from
resurrecting stale state.

Publication designs
-------------------
``sync``        one step drains the whole inbox and swaps the forwarding table
                atomically.
``incremental`` one step applies one message and publishes in two observable
                phases: withdraw changed prefixes, snapshot, install new ones.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .model import FwdView, ModelError, Topology, TopoView
from .routing import (
    DEFAULT_KEY,
    DEFAULT_PREFIX,
    Route,
    SummaryAds,
    SUMMARY_SUFFIX,
    compute_rib,
    default_reachability,
    node_prefix,
    summary_prefix,
    summary_reachability,
)

Half = Tuple[str, str]


# ---------------------------------------------------------------------------
# Scripted faults
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LinkEvent:
    """A scripted local fault or recovery on one directed half."""

    a: str
    b: str
    action: str  # "down" | "up"

    def __post_init__(self) -> None:
        if self.action not in ("down", "up"):
            raise ModelError(f"unknown link action {self.action!r}")
        if self.a == self.b:
            raise ModelError("link event endpoints must differ")

    @property
    def half_key(self) -> str:
        return f"{self.a}->{self.b}"

    @property
    def link_key(self) -> str:
        return f"{min(self.a, self.b)}--{max(self.a, self.b)}"

    def label(self) -> str:
        return f"{self.action} {self.half_key}"


@dataclass(frozen=True)
class Delta:
    """State change of one directed half, versioned per half."""

    a: str
    b: str
    up: bool
    version: int = 1

    def __post_init__(self) -> None:
        if self.a == self.b:
            raise ModelError("delta endpoints must differ")
        if self.version < 1:
            raise ModelError("delta versions start at 1")

    @property
    def half(self) -> Half:
        return (self.a, self.b)

    @property
    def link_key(self) -> str:
        return f"{min(self.a, self.b)}--{max(self.a, self.b)}"

    def label(self) -> str:
        return f"{'up' if self.up else 'down'} {self.a}->{self.b}"


@dataclass(frozen=True)
class Fault:
    """A named outage plus a recovery; versions assigned per half."""

    name: str
    outage: Tuple[LinkEvent, ...]
    recovery: Tuple[LinkEvent, ...]

    def __post_init__(self) -> None:
        if not self.outage:
            raise ModelError("fault needs at least one outage event")
        if any(e.action != "down" for e in self.outage):
            raise ModelError("outage events must be 'down'")
        if any(e.action != "up" for e in self.recovery):
            raise ModelError("recovery events must be 'up'")
        failed = {e.link_key for e in self.outage}
        stray = [e.label() for e in self.recovery if e.link_key not in failed]
        if stray:
            raise ModelError(f"recovery touches links that never failed: {stray}")

    def scripted(self) -> Tuple[Tuple[LinkEvent, Delta], ...]:
        versions: Dict[str, int] = {}
        out: List[Tuple[LinkEvent, Delta]] = []
        for ev in self.outage + self.recovery:
            versions[ev.half_key] = versions.get(ev.half_key, 0) + 1
            out.append((ev, Delta(ev.a, ev.b, ev.action == "up", versions[ev.half_key])))
        return tuple(out)

    def outage_deltas(self) -> List[Delta]:
        return [d for _, d in self.scripted()[: len(self.outage)]]

    def recovery_deltas(self) -> List[Delta]:
        return [d for _, d in self.scripted()[len(self.outage) :]]

    def recovery_events(self) -> List[LinkEvent]:
        return list(self.recovery)


@dataclass(frozen=True)
class SummaryAd:
    border: str
    leaf: str
    advertised: bool
    version: int

    @property
    def key(self) -> Tuple[str, str]:
        return (self.border, self.leaf)

    def label(self) -> str:
        return (
            f"{self.border}:{self.leaf}{SUMMARY_SUFFIX} "
            f"{'up' if self.advertised else 'down'}"
        )


@dataclass(frozen=True)
class Message:
    kind: str  # "link" | "summary"
    version: int
    hops: int = 0
    delta: Optional[Delta] = None
    ad: Optional[SummaryAd] = None

    def label(self) -> str:
        if self.kind == "link":
            assert self.delta is not None
            return self.delta.label()
        assert self.ad is not None
        return self.ad.label()


# ---------------------------------------------------------------------------
# Observations
# ---------------------------------------------------------------------------


@dataclass
class PathState:
    source: str
    target: str
    status: str  # "ok" | "no-route" | "blackhole" | "loop"
    path: List[str] = field(default_factory=list)
    prefix: str = ""
    expected: bool = False
    half_link: bool = False

    def label(self) -> str:
        hops = "->".join(self.path) if self.path else "-"
        tag = " expected" if self.expected else ""
        half = " half-link" if self.half_link else ""
        return f"{self.source}->{self.target} [{self.prefix}] {self.status}{tag}{half} {hops}"


@dataclass
class SummaryState:
    border: str
    leaf: str
    advertised: bool
    physically_reachable: List[str]
    installed_by: List[str] = field(default_factory=list)

    @property
    def stale(self) -> bool:
        """Advertised while the border cannot physically reach a leaf member."""
        return self.advertised and not self.physically_reachable

    @property
    def missing(self) -> bool:
        """Withdrawn although the border physically can reach a leaf member."""
        return (not self.advertised) and bool(self.physically_reachable)

    def label(self) -> str:
        state = "up" if self.advertised else "down"
        reach = ",".join(self.physically_reachable) or "-"
        users = ",".join(self.installed_by) or "-"
        return (
            f"{self.border}:{self.leaf}{SUMMARY_SUFFIX} {state} "
            f"physical={reach} installed_by={users}"
        )


@dataclass
class Snapshot:
    step: int
    node: str
    phase: str  # "apply" | "withdraw"
    lost: List[str] = field(default_factory=list)
    loops: List[str] = field(default_factory=list)
    half_links: List[str] = field(default_factory=list)
    stale_summaries: List[str] = field(default_factory=list)
    missing_summaries: List[str] = field(default_factory=list)
    inbox_total: int = 0

    @property
    def anomalous(self) -> bool:
        return bool(self.lost or self.loops or self.half_links)

    def label(self) -> str:
        return (
            f"step{self.step} {self.node} {self.phase}: "
            f"lost={len(self.lost)} loops={len(self.loops)} "
            f"half={len(self.half_links)} staleSum={len(self.stale_summaries)}"
        )


@dataclass
class Step:
    index: int
    node: str
    kind: str
    messages: List[str]
    hops: int
    changed: int
    stale: int = 0

    def label(self) -> str:
        return (
            f"#{self.index} {self.node} {self.kind} "
            f"[{', '.join(self.messages)}] hops={self.hops} changed={self.changed}"
        )


@dataclass
class ConvergenceStats:
    steps: int
    forwarding_writes: int
    summary_transitions: int
    snapshots: int
    lost_snapshots: int
    loop_snapshots: int
    half_link_snapshots: int
    stale_summary_snapshots: int
    missing_summary_snapshots: int
    max_hops: int
    stale_messages: int

    def label(self) -> str:
        return (
            f"{self.steps} steps, {self.forwarding_writes} fwd writes, "
            f"{self.summary_transitions} summary transitions, "
            f"{self.lost_snapshots} lost / {self.loop_snapshots} loop / "
            f"{self.half_link_snapshots} half-link / "
            f"{self.stale_summary_snapshots} stale-summary / "
            f"{self.missing_summary_snapshots} missing-summary snapshots, "
            f"max hops {self.max_hops}, {self.stale_messages} stale msgs dropped"
        )

    def cost(self) -> int:
        """One scalar for the design comparison (lower is better)."""
        return (
            2 * self.steps
            + self.forwarding_writes
            + 3 * self.summary_transitions
            + 2 * self.lost_snapshots
            + 3 * self.loop_snapshots
            + 2 * self.half_link_snapshots
            + 3 * self.stale_summary_snapshots
            + self.missing_summary_snapshots
        )


@dataclass
class ReplayResult:
    design: str
    mode: str
    steps: List[Step]
    stats: ConvergenceStats
    paths: List[PathState]
    summaries: List[SummaryState]
    final_fwd: Dict[str, FwdView]
    final_views: Dict[str, TopoView]
    snapshots: List[Snapshot]

    @property
    def lost(self) -> List[PathState]:
        return [p for p in self.paths if p.expected and p.status != "ok"]

    @property
    def loops(self) -> List[PathState]:
        return [p for p in self.paths if p.status == "loop"]

    @property
    def half_links(self) -> List[PathState]:
        return [p for p in self.paths if p.status == "ok" and p.half_link]

    @property
    def anomalies(self) -> List[PathState]:
        return [p for p in self.paths if p.expected and p.status != "ok"] + [
            p for p in self.paths if p.status == "loop" and not p.expected
        ]

    @property
    def healthy(self) -> bool:
        return (
            not self.lost
            and not self.loops
            and not self.half_links
            and not any(s.stale or s.missing for s in self.summaries)
        )

    @property
    def converged_cleanly(self) -> bool:
        return (
            not self.lost
            and not self.loops
            and not self.half_links
            and not any(s.stale for s in self.summaries)
        )

    def first_anomaly(self) -> Optional[Snapshot]:
        for snap in self.snapshots:
            if snap.anomalous:
                return snap
        return None

    def label(self) -> str:
        return (
            f"{self.design}/{self.mode}: {self.stats.label()}; "
            f"final lost={len(self.lost)} loops={len(self.loops)} "
            f"half={len(self.half_links)}"
        )

    def witness(self, limit: int = 6) -> List[str]:
        rows = [p.label() for p in self.anomalies[:limit]]
        if len(self.anomalies) > limit:
            rows.append(f"... {len(self.anomalies) - limit} more")
        return rows


# ---------------------------------------------------------------------------
# Replay
# ---------------------------------------------------------------------------


def _clone(view: TopoView) -> TopoView:
    out = TopoView(view.nodes)
    out.edges = set(view.edges)
    return out


class Replay:
    """Independent routers driven by an explicit per-node message queue."""

    def __init__(
        self, topo: Topology, design: str = "sync", *, strict_versions: bool = True
    ) -> None:
        if design not in ("sync", "incremental"):
            raise ModelError(f"unknown design {design!r}")
        self.topo = topo
        self.design = design
        self.strict = strict_versions
        self.physical: Set[Half] = {
            (link.u, link.v) for link in topo.links
        } | {(link.v, link.u) for link in topo.links}
        self.views: Dict[str, TopoView] = {
            n: TopoView.from_topology(topo) for n in topo.nodes
        }
        self.ribs: Dict[str, Dict[str, Route]] = {}
        self.fwd: Dict[str, FwdView] = {n: FwdView(n) for n in topo.nodes}
        self.inbox: Dict[str, List[Message]] = {n: [] for n in topo.nodes}
        self.link_version: Dict[Tuple[str, Half], int] = {}
        self.summary_version: Dict[Tuple[str, Tuple[str, str]], int] = {}
        self.ad_version: Dict[Tuple[str, str], int] = {}
        self.ads: Dict[Tuple[str, str], bool] = {}
        self.ads_seen: Dict[str, SummaryAds] = {n: {} for n in topo.nodes}
        self._seen_messages: Set[Tuple] = set()
        self.steps: List[Step] = []
        self.snapshots: List[Snapshot] = []
        self.writes = 0
        self.summary_transitions = 0
        self.stale_messages = 0
        self.max_hops = 0
        self._init_routing()

    # -- setup -------------------------------------------------------------

    def _init_routing(self) -> None:
        for leaf in self.topo.leaf_domains():
            border = self.topo.border_of(leaf)
            up = self._border_advertises(border, leaf)
            self._set_ad(border, leaf, up, count=False)
        for leaf in self.topo.leaf_domains():
            border = self.topo.border_of(leaf)
            up = self._border_advertises(border, DEFAULT_KEY)
            self._set_ad(border, DEFAULT_KEY, up, count=False)
        for node in self.topo.nodes:
            self.ribs[node] = compute_rib(
                node, self.topo, self.views[node], self.ads_seen[node]
            )
            self._publish(node, {}, self.ribs[node], phases=False, snapshot=False)
        self.writes = 0  # the initial install is the baseline, not a cost

    def _set_ad(self, border: str, leaf: str, up: bool, *, count: bool) -> None:
        key = (border, leaf)
        was = self.ads.get(key, False)
        self.ads[key] = up
        if was == up and key in self.ad_version:
            return
        self.ad_version[key] = self.ad_version.get(key, 0) + 1
        if count:
            self.summary_transitions += 1
        for node in self.topo.nodes:
            self.summary_version[(node, key)] = max(
                self.summary_version.get((node, key), 0), self.ad_version[key]
            )
            self.ads_seen[node][key] = up

    # -- physical truth ----------------------------------------------------

    def _set_physical(self, delta: Delta) -> None:
        if delta.up:
            self.physical.add(delta.half)
        else:
            self.physical.discard(delta.half)

    def link_up(self, u: str, v: str) -> bool:
        """Bidirectional physical usability: both halves must be up."""
        return (u, v) in self.physical and (v, u) in self.physical

    def wire_up(self, u: str, v: str) -> bool:
        """Data-plane traversal: the single directed half only."""
        return (u, v) in self.physical

    def physical_graph(self) -> Topology:
        links = [
            link
            for link in self.topo.links
            if self.link_up(link.u, link.v)
        ]
        return Topology(self.topo.nodes[:], links)

    def expected_reachable(self) -> Set[Tuple[str, str]]:
        graph = self.physical_graph()
        reach: Set[Tuple[str, str]] = set()
        for src in self.topo.nodes:
            dist = graph.dist_from(src)
            for dst in dist:
                if dst != src:
                    reach.add((src, dst))
        return reach

    # -- delivery and application -----------------------------------------

    def deliver(self, node: str, message: Message) -> None:
        if node not in self.inbox:
            raise ModelError(f"unknown node {node!r}")
        self.inbox[node].append(message)

    def inject_delta(self, delta: Delta, at: Optional[str] = None) -> None:
        if self.topo.link_between(delta.a, delta.b) is None:
            raise ModelError(f"delta {delta.label()} references a missing link")
        self._set_physical(delta)
        self.deliver(at or delta.a, Message("link", delta.version, 0, delta=delta))

    def inject_deltas(
        self, deltas: Iterable[Delta], origins: Optional[Dict[Half, str]] = None
    ) -> None:
        origins = origins or {}
        for delta in deltas:
            self.inject_delta(delta, origins.get(delta.half))

    def inject_outage(self, fault: Fault) -> None:
        self.inject_deltas(fault.outage_deltas())

    def inject_recovery(
        self, fault: Fault, order: Optional[Sequence[Delta]] = None
    ) -> None:
        self.inject_deltas(order if order is not None else fault.recovery_deltas())

    def quiescent(self) -> bool:
        return not any(self.inbox.values())

    def pending(self) -> List[str]:
        return [n for n in self.topo.nodes if self.inbox[n]]

    def step(self, node: str) -> Optional[Step]:
        if not self.inbox[node]:
            return None
        queued = list(self.inbox[node])
        batch = queued if self.design == "sync" else queued[:1]
        self.inbox[node] = queued[len(batch) :]

        applied: List[Message] = []
        stale = 0
        for message in batch:
            if self._is_stale(node, message):
                stale += 1
                continue
            self._apply(node, message)
            applied.append(message)

        if not applied:
            return Step(
                len(self.steps), node, "stale", [m.label() for m in batch],
                max((m.hops for m in batch), default=0), 0, stale,
            )

        old = self.ribs.get(node, {})
        new = compute_rib(node, self.topo, self.views[node], self.ads_seen[node])
        changed = _changed(old, new)
        self.ribs[node] = new
        self.writes += self._publish(
            node, old, new, phases=self.design == "incremental", snapshot=True
        )

        hops = max(m.hops for m in applied)
        self.max_hops = max(self.max_hops, hops)
        kinds = {m.kind for m in applied}
        kind = kinds.pop() if len(kinds) == 1 else "mixed"
        step = Step(
            len(self.steps), node, kind, [m.label() for m in applied],
            hops, len(changed), stale,
        )
        self.steps.append(step)
        self._snapshot(step, "apply")
        for message in applied:
            self._flood(node, message)
        return step

    def _is_stale(self, node: str, message: Message) -> bool:
        if message.kind == "link":
            delta = message.delta
            assert delta is not None
            key = (node, delta.half, delta.up, delta.version)
            if key in self._seen_messages:
                # Plain duplicate suppression: identical messages are dropped,
                # but an older version can still arrive after a newer one.
                self.stale_messages += 1
                return True
            self._seen_messages.add(key)
            if not self.strict:
                return False
            seen = self.link_version.get((node, delta.half), 0)
            if delta.version <= seen:
                self.stale_messages += 1
                return True
            self.link_version[(node, delta.half)] = delta.version
            return False
        ad = message.ad
        assert ad is not None
        key = (node, ad.key, ad.advertised, ad.version)
        if key in self._seen_messages:
            self.stale_messages += 1
            return True
        self._seen_messages.add(key)
        if not self.strict:
            return False
        seen = self.summary_version.get((node, ad.key), 0)
        if ad.version <= seen:
            self.stale_messages += 1
            return True
        self.summary_version[(node, ad.key)] = ad.version
        return False

    def _apply(self, node: str, message: Message) -> None:
        if message.kind == "link":
            delta = message.delta
            assert delta is not None
            self.views[node].set_edge(delta.a, delta.b, delta.up)
            self._maybe_originate_ads(node)
        else:
            ad = message.ad
            assert ad is not None
            self.ads_seen[node][ad.key] = ad.advertised

    def _flood(self, node: str, message: Message) -> None:
        for peer in self.topo.neighbors(node):
            self.inbox[peer].append(
                Message(
                    message.kind, message.version, message.hops + 1,
                    delta=message.delta, ad=message.ad,
                )
            )

    # -- border summary advertisements ------------------------------------

    def _border_advertises(self, border: str, leaf: str) -> bool:
        if not self.topo.is_border(border):
            return False
        if leaf == DEFAULT_KEY:
            return bool(default_reachability(self.topo, border, self.views[border]))
        return bool(summary_reachability(self.topo, border, leaf, self.views[border]))

    def _maybe_originate_ads(self, node: str) -> None:
        """A border re-advertises when its own view of reachability flips."""
        if not self.topo.domains or not self.topo.is_border(node):
            return
        for leaf in [*self.topo.leaf_domains(), DEFAULT_KEY]:
            if leaf != DEFAULT_KEY and self.topo.border_of(leaf) != node:
                continue
            key = (node, leaf)
            up = self._border_advertises(node, leaf)
            if up == self.ads.get(key, False):
                continue
            self.ads[key] = up
            self.ad_version[key] = self.ad_version.get(key, 0) + 1
            self.summary_transitions += 1
            self.ads_seen[node][key] = up
            self.summary_version[(node, key)] = self.ad_version[key]
            ad = SummaryAd(node, leaf, up, self.ad_version[key])
            for peer in self.topo.neighbors(node):
                self.inbox[peer].append(Message("summary", ad.version, 0, ad=ad))

    # -- forwarding publication -------------------------------------------

    def _publish(
        self,
        node: str,
        old: Dict[str, Route],
        new: Dict[str, Route],
        *,
        phases: bool,
        snapshot: bool,
    ) -> int:
        fwd = self.fwd[node]
        changed = _changed(old, new)
        writes = 0
        if phases:
            for prefix in sorted(changed):
                if prefix in old:
                    fwd.withdraw(prefix)
                    writes += 1
            if changed and snapshot:
                self._snapshot_mid(node)
            for prefix in sorted(changed):
                route = new.get(prefix)
                if route is None or route.next_hop is None or route.out_link is None:
                    continue
                fwd.install(prefix, route.next_hop, route.out_link)
                writes += 1
            return writes
        for prefix in sorted(changed):
            route = new.get(prefix)
            if route is None or route.next_hop is None or route.out_link is None:
                if prefix in old:
                    fwd.withdraw(prefix)
                    writes += 1
            else:
                fwd.install(prefix, route.next_hop, route.out_link)
                writes += 1
        return writes

    # -- driving -----------------------------------------------------------

    def drain(self, node_order: Optional[Sequence[str]] = None) -> List[Step]:
        """Round-robin the nodes until every inbox is empty.

        One pass over ``node_order`` is one delivery round, so the node order
        *is* the local update order under study.
        """
        nodes = list(node_order) if node_order else list(self.topo.nodes)
        out: List[Step] = []
        guard = 0
        while not self.quiescent():
            guard += 1
            if guard > 10000:
                raise ModelError("replay did not quiesce")
            progressed = False
            for node in nodes:
                if self.inbox[node]:
                    step = self.step(node)
                    if step is not None:
                        out.append(step)
                        progressed = True
            if not progressed:
                raise ModelError("replay stalled with non-empty inboxes")
        return out

    def run_schedule(self, schedule: Sequence[Tuple[str, Delta]]) -> List[Step]:
        """Apply exactly these ``(node, delta)`` picks in order, flooding each.

        Physical state follows the picks, so this models an operator restoring
        one half and letting the routers react before the next pick.
        """
        out: List[Step] = []
        for node, delta in schedule:
            self.inject_delta(delta, at=node)
            step = self.step(node)
            if step is not None:
                out.append(step)
        return out

    # -- observation -------------------------------------------------------

    def lookup(self, router: str, dst: str) -> Tuple[Optional[str], Optional[str]]:
        """Longest-prefix match: host route, then leaf summary, then default."""
        host = node_prefix(dst)
        entry = self.fwd[router].entry(host)
        if entry is not None:
            return host, entry.next_hop
        if self.topo.domains:
            leaf = self.topo.leaf_of(dst)
            if leaf is not None:
                summary = summary_prefix(leaf)
                entry = self.fwd[router].entry(summary)
                if entry is not None:
                    return summary, entry.next_hop
            default = self.fwd[router].entry(DEFAULT_PREFIX)
            if default is not None:
                return DEFAULT_PREFIX, default.next_hop
        return None, None

    def trace(self, src: str, dst: str) -> PathState:
        expected = (src, dst) in self._expected_cache()
        path = [src]
        current = src
        seen = {src}
        first_prefix = ""
        half_link = False
        while current != dst:
            prefix, hop = self.lookup(current, dst)
            if not first_prefix:
                first_prefix = prefix or ""
            if prefix is None:
                return PathState(src, dst, "no-route", path, first_prefix, expected, half_link)
            if hop is None or self.topo.link_between(current, hop) is None:
                return PathState(src, dst, "blackhole", path, prefix, expected, half_link)
            if not self.wire_up(current, hop):
                return PathState(src, dst, "blackhole", path, prefix, expected, half_link)
            if not self.link_up(current, hop):
                half_link = True
            path.append(hop)
            if hop in seen:
                return PathState(src, dst, "loop", path, prefix, expected, half_link)
            seen.add(hop)
            current = hop
        return PathState(src, dst, "ok", path, first_prefix or node_prefix(dst), expected, half_link)

    def _expected_cache(self) -> Set[Tuple[str, str]]:
        key = frozenset(self.physical)
        cache = getattr(self, "_expected_memo", None)
        if cache is None or cache[0] != key:
            memo = self.expected_reachable()
            self._expected_memo = (key, memo)
            return memo
        return cache[1]

    def paths(self) -> List[PathState]:
        return [
            self.trace(s, d)
            for s in self.topo.nodes
            for d in self.topo.nodes
            if s != d
        ]

    def summaries(self) -> List[SummaryState]:
        out: List[SummaryState] = []
        if not self.topo.domains:
            return out
        physical = self.physical_graph()
        for leaf in self.topo.leaf_domains():
            border = self.topo.border_of(leaf)
            reach: List[str] = []
            if border in physical.node_set():
                dist = physical.dist_from(border)
                reach = sorted(
                    m for m in self.topo.domains[leaf] if m != border and m in dist
                )
            users = [
                n
                for n in self.topo.nodes
                if n != border
                and self.fwd[n].entry(summary_prefix(leaf)) is not None
            ]
            out.append(
                SummaryState(
                    border, leaf, self.ads.get((border, leaf), False), reach, sorted(users)
                )
            )
        return out

    def _observe(self, step: int, node: str, phase: str) -> Snapshot:
        paths = self.paths()
        summaries = self.summaries()
        return Snapshot(
            step=step,
            node=node,
            phase=phase,
            lost=[p.label() for p in paths if p.expected and p.status != "ok"],
            loops=[p.label() for p in paths if p.status == "loop"],
            half_links=[p.label() for p in paths if p.status == "ok" and p.half_link],
            stale_summaries=[s.label() for s in summaries if s.stale],
            missing_summaries=[s.label() for s in summaries if s.missing],
            inbox_total=sum(len(v) for v in self.inbox.values()),
        )

    def _snapshot(self, step: Step, phase: str) -> None:
        self.snapshots.append(self._observe(step.index, step.node, phase))

    def _snapshot_mid(self, node: str) -> None:
        self.snapshots.append(self._observe(len(self.steps), node, "withdraw"))

    # -- final record ------------------------------------------------------

    def result(self, mode: str = "steady") -> ReplayResult:
        snaps = list(self.snapshots)
        return ReplayResult(
            design=self.design,
            mode=mode,
            steps=list(self.steps),
            stats=ConvergenceStats(
                steps=len(self.steps),
                forwarding_writes=self.writes,
                summary_transitions=self.summary_transitions,
                snapshots=len(snaps),
                lost_snapshots=sum(1 for s in snaps if s.lost),
                loop_snapshots=sum(1 for s in snaps if s.loops),
                half_link_snapshots=sum(1 for s in snaps if s.half_links),
                stale_summary_snapshots=sum(1 for s in snaps if s.stale_summaries),
                missing_summary_snapshots=sum(1 for s in snaps if s.missing_summaries),
                max_hops=self.max_hops,
                stale_messages=self.stale_messages,
            ),
            paths=self.paths(),
            summaries=self.summaries(),
            final_fwd={n: v.copy() for n, v in self.fwd.items()},
            final_views={n: _clone(v) for n, v in self.views.items()},
            snapshots=snaps,
        )


def _changed(old: Dict[str, Route], new: Dict[str, Route]) -> Set[str]:
    return {
        p
        for p in set(old) | set(new)
        if old.get(p) is None
        or new.get(p) is None
        or old[p].identity() != new[p].identity()
        or old[p].cost != new[p].cost
    }


# ---------------------------------------------------------------------------
# Drivers
# ---------------------------------------------------------------------------


def run_script(
    topo: Topology,
    deltas: Sequence[Delta],
    design: str = "sync",
    *,
    strict_versions: bool = True,
    node_order: Optional[Sequence[str]] = None,
) -> ReplayResult:
    replay = Replay(topo, design, strict_versions=strict_versions)
    replay.inject_deltas(deltas)
    replay.drain(node_order)
    return replay.result()


def run_outage_then_recovery(
    topo: Topology,
    fault: Fault,
    design: str = "sync",
    *,
    recovery_order: Optional[Sequence[Delta]] = None,
    node_order: Optional[Sequence[str]] = None,
    strict_versions: bool = True,
) -> Tuple[ReplayResult, ReplayResult]:
    """Converge the outage, reset counters, then replay the recovery."""
    replay = Replay(topo, design, strict_versions=strict_versions)
    replay.inject_outage(fault)
    replay.drain(node_order)
    outage = replay.result(mode="outage")

    replay.steps = []
    replay.snapshots = []
    replay.writes = replay.summary_transitions = replay.stale_messages = 0
    replay.max_hops = 0
    replay.inject_recovery(fault, recovery_order)
    replay.drain(node_order)
    return outage, replay.result(mode="recovery")


def replay_events(
    topo: Topology,
    fault: Fault,
    design: str,
    recovery_order: Sequence[LinkEvent],
    *,
    node_order: Optional[Sequence[str]] = None,
    strict_versions: bool = True,
) -> ReplayResult:
    """Replay a *specific* recovery event order from the converged outage."""
    version_of = {ev.half_key: d.version for ev, d in fault.scripted()}
    deltas = [Delta(ev.a, ev.b, True, version_of[ev.half_key]) for ev in recovery_order]
    _, result = run_outage_then_recovery(
        topo, fault, design, recovery_order=deltas, node_order=node_order,
        strict_versions=strict_versions,
    )
    return result


def run_interleaved(
    topo: Topology,
    outage: Sequence[Delta],
    recovery: Sequence[Delta],
    design: str = "sync",
    *,
    node_order: Optional[Sequence[str]] = None,
    strict_versions: bool = True,
) -> ReplayResult:
    """Apply every delta up front, then drain once; used for order search."""
    replay = Replay(topo, design, strict_versions=strict_versions)
    replay.inject_deltas(outage)
    replay.drain(node_order)
    replay.steps = []
    replay.snapshots = []
    replay.writes = replay.summary_transitions = replay.stale_messages = 0
    replay.max_hops = 0
    replay.inject_deltas(recovery)
    replay.drain(node_order)
    return replay.result(mode="recovery")


# ---------------------------------------------------------------------------
# Order search
# ---------------------------------------------------------------------------


@dataclass
class Witness:
    kind: str
    design: str
    sequence: List[str]
    step: int
    phase: str
    snapshot: Snapshot
    result: ReplayResult

    def render(self) -> str:
        lines = [
            f"{self.design}: {self.kind} at local update {self.step} "
            f"({self.phase} phase)",
            "  sequence:",
        ]
        lines += [f"    {i + 1}. {s}" for i, s in enumerate(self.sequence)]
        lines.append("  observed:")
        for row in self.snapshot.lost[:4]:
            lines.append(f"    lost  {row}")
        for row in self.snapshot.loops[:4]:
            lines.append(f"    loop  {row}")
        for row in self.snapshot.half_links[:4]:
            lines.append(f"    half  {row}")
        for row in self.snapshot.stale_summaries[:4]:
            lines.append(f"    stale {row}")
        return "\n".join(lines)


def search_orders(
    topo: Topology,
    fault: Fault,
    *,
    design: str = "incremental",
    kind: str = "any",
    node_orders: Optional[Sequence[Sequence[str]]] = None,
    max_events: Optional[int] = None,
) -> List[Witness]:
    """Exhaustively enumerate recovery event orders x drain orders.

    Yields every distinct witness for ``kind``; the first anomaly in each
    replay determines its step count.
    """
    return search_orders_multi(
        topo,
        fault,
        design=design,
        kinds=(kind,),
        node_orders=node_orders,
        max_events=max_events,
    )[kind]


def search_orders_multi(
    topo: Topology,
    fault: Fault,
    *,
    design: str = "incremental",
    kinds: Sequence[str] = ("lost", "loop", "half-link", "stale-summary"),
    node_orders: Optional[Sequence[Sequence[str]]] = None,
    max_events: Optional[int] = None,
) -> Dict[str, List[Witness]]:
    """One replay per (event order, drain order), checked for every kind.

    ``minimal_sequences`` asks for four anomaly kinds at once; sharing the
    replay makes it four times cheaper than searching kind by kind.  Each
    kind still gets every distinct witness, sorted by (step, sequence).
    """
    events = fault.recovery_events()
    limit = max_events or len(events)
    if limit > 8:
        raise ModelError("order search is capped at 8 recovery events")
    if len(events) <= 8:
        event_orders = [
            list(p) for length in range(1, limit + 1) for p in itertools.permutations(events, length)
        ]
    else:  # pragma: no cover - guarded above
        event_orders = []  # type: ignore[assignment]
    orders = node_orders or default_node_orders(topo)
    out: Dict[str, List[Witness]] = {kind: [] for kind in kinds}
    seen: Set[Tuple[Tuple[str, ...], Tuple[str, ...]]] = set()
    for order in event_orders:
        for node_order in orders:
            key = (tuple(e.half_key for e in order), tuple(node_order))
            if key in seen:
                continue
            seen.add(key)
            result = replay_events(
                topo, fault, design, order, node_order=list(node_order)
            )
            sequence = [f"apply {e.label()}" for e in order] + [
                f"drain {', '.join(node_order)}"
            ]
            for kind in kinds:
                snap = _first_matching(result, kind)
                if snap is None:
                    continue
                out[kind].append(
                    Witness(
                        kind=kind,
                        design=design,
                        sequence=sequence,
                        step=snap.step + 1,
                        phase=snap.phase,
                        snapshot=snap,
                        result=result,
                    )
                )
    for witnesses in out.values():
        witnesses.sort(key=lambda w: (w.step, w.sequence))
    return out


def shortest_witness(
    topo: Topology,
    fault: Fault,
    *,
    design: str = "incremental",
    kind: str = "any",
    node_orders: Optional[Sequence[Sequence[str]]] = None,
    max_events: Optional[int] = None,
) -> Optional[Witness]:
    witnesses = search_orders(
        topo, fault, design=design, kind=kind,
        node_orders=node_orders, max_events=max_events,
    )
    return witnesses[0] if witnesses else None


def default_node_orders(topo: Topology) -> List[List[str]]:
    """Forward, reverse, and each link's endpoints first."""
    base = list(topo.nodes)
    orders: List[List[str]] = [base, list(reversed(base)), sorted(base)]
    for link in topo.links:
        pair = [link.u, link.v]
        rest = [n for n in base if n not in pair]
        orders.append(pair + rest)
        orders.append(list(reversed(pair)) + rest)
    unique: List[List[str]] = []
    seen: Set[Tuple[str, ...]] = set()
    for order in orders:
        key = tuple(order)
        if key not in seen:
            seen.add(key)
            unique.append(order)
    return unique


def _first_matching(result: ReplayResult, kind: str) -> Optional[Snapshot]:
    checkers = {
        "any": lambda s: s.anomalous,
        "lost": lambda s: bool(s.lost),
        "loop": lambda s: bool(s.loops),
        "half-link": lambda s: bool(s.half_links),
        "stale-summary": lambda s: bool(s.stale_summaries),
    }
    if kind not in checkers:
        raise ModelError(f"unknown witness kind {kind!r}")
    check = checkers[kind]
    for snap in result.snapshots:
        if check(snap):
            return snap
    return None
