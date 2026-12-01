"""Comparison and reporting helpers on top of the replay engine.

The engine answers "what happens for this order"; this module answers the
teaching questions:

* what is the shortest local update sequence that loses a valid path or puts a
  packet in a loop?
* does the way routes are published (one atomic swap vs. step-by-step) change
  the convergence cost, and by how much?
* do summary routes appear and disappear together with the reachability they
  stand for?
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

from .engine import (
    Delta,
    Fault,
    Replay,
    ReplayResult,
    Witness,
    default_node_orders,
    replay_events,
    search_orders_multi,
)
from .model import Topology


# ---------------------------------------------------------------------------
# Minimal anomaly sequences
# ---------------------------------------------------------------------------


def minimal_sequences(
    topo: Topology,
    fault: Fault,
    *,
    design: str = "incremental",
    kinds: Sequence[str] = ("lost", "loop", "half-link", "stale-summary"),
    node_orders: Optional[Sequence[Sequence[str]]] = None,
) -> Dict[str, Optional[Witness]]:
    """Shortest witness of each anomaly kind, or None when none exists."""
    found = search_orders_multi(
        topo, fault, design=design, kinds=kinds, node_orders=node_orders
    )
    return {
        kind: (found[kind][0] if found.get(kind) else None) for kind in kinds
    }


def render_minimal(topo: Topology, fault: Fault, design: str) -> str:
    rows: List[str] = [f"minimal local-update sequences ({design})"]
    found = minimal_sequences(topo, fault, design=design)
    for kind, witness in found.items():
        if witness is None:
            rows.append(f"  {kind:13s}: none")
            continue
        rows += ["  " + line for line in witness.render().splitlines()]
    return "\n".join(rows)


# ---------------------------------------------------------------------------
# Convergence cost comparison
# ---------------------------------------------------------------------------


@dataclass
class CostRow:
    design: str
    events: List[str]
    drain: List[str]
    steps: int
    writes: int
    summary_transitions: int
    lost_snapshots: int
    loop_snapshots: int
    half_link_snapshots: int
    stale_summary_snapshots: int
    cost: int

    def label(self) -> str:
        return (
            f"{self.design:11s} events={'/'.join(e.split()[1] for e in self.events):48s} "
            f"drain={''.join(n[0] for n in self.drain):6s} "
            f"steps={self.steps:3d} writes={self.writes:3d} "
            f"sumx={self.summary_transitions} lost={self.lost_snapshots:3d} "
            f"loop={self.loop_snapshots} half={self.half_link_snapshots:2d} "
            f"stale={self.stale_summary_snapshots:2d} cost={self.cost:4d}"
        )


def cost_rows(
    topo: Topology,
    fault: Fault,
    *,
    designs: Sequence[str] = ("sync", "incremental"),
    node_orders: Optional[Sequence[Sequence[str]]] = None,
    max_event_orders: int = 24,
) -> List[CostRow]:
    """Replay every recovery event order under every design; return cost rows.

    Both designs see the same event orders and the same drain orders, so the
    only difference is publication style.
    """
    events = fault.recovery_events()
    event_orders = [
        list(p) for p in itertools.islice(itertools.permutations(events), 0, max_event_orders)
    ]
    orders = node_orders or default_node_orders(topo)
    rows: List[CostRow] = []
    for order in event_orders:
        for drain in orders:
            for design in designs:
                result = replay_events(topo, fault, design, order, node_order=list(drain))
                stats = result.stats
                rows.append(
                    CostRow(
                        design=design,
                        events=[f"apply {e.label()}" for e in order],
                        drain=list(drain),
                        steps=stats.steps,
                        writes=stats.forwarding_writes,
                        summary_transitions=stats.summary_transitions,
                        lost_snapshots=stats.lost_snapshots,
                        loop_snapshots=stats.loop_snapshots,
                        half_link_snapshots=stats.half_link_snapshots,
                        stale_summary_snapshots=stats.stale_summary_snapshots,
                        cost=stats.cost(),
                    )
                )
    return rows


@dataclass
class DesignSummary:
    design: str
    runs: int
    best: CostRow
    worst: CostRow
    total_cost: int

    @property
    def mean_cost(self) -> float:
        return self.total_cost / self.runs if self.runs else 0.0

    def label(self) -> str:
        return (
            f"{self.design:11s} runs={self.runs} mean={self.mean_cost:7.1f} "
            f"best={self.best.cost} worst={self.worst.cost}"
        )


def summarize_designs(rows: Sequence[CostRow]) -> List[DesignSummary]:
    by_design: Dict[str, List[CostRow]] = {}
    for row in rows:
        by_design.setdefault(row.design, []).append(row)
    out: List[DesignSummary] = []
    for design, group in sorted(by_design.items()):
        ordered = sorted(group, key=lambda r: (r.cost, r.steps, r.writes))
        out.append(
            DesignSummary(
                design=design,
                runs=len(group),
                best=ordered[0],
                worst=ordered[-1],
                total_cost=sum(r.cost for r in group),
            )
        )
    return out


# ---------------------------------------------------------------------------
# Summary lifecycle audit
# ---------------------------------------------------------------------------


@dataclass
class SummaryEvent:
    step: int
    node: str
    leaf: str
    advertised: bool
    physical_members: List[str]

    def label(self) -> str:
        state = "up" if self.advertised else "down"
        members = ",".join(self.physical_members) or "-"
        return f"step{self.step} {self.node}:{self.leaf} {state} physical={members}"


def summary_lifecycle(result: ReplayResult) -> List[str]:
    """Every advertisement state seen in the replay, in order.

    The point is to check the invariant "summary exists while the border has a
    physically reachable member, and is withdrawn when it does not" step by
    step, rather than only at the end.
    """
    rows: List[str] = []
    for snap in result.snapshots:
        for line in snap.stale_summaries:
            text = f"stale  {line}"
            if not rows or rows[-1] != text:
                rows.append(text)
        for line in snap.missing_summaries:
            text = f"missing {line}"
            if not rows or rows[-1] != text:
                rows.append(text)
    final = {s.leaf: s for s in result.summaries}
    for leaf, state in sorted(final.items()):
        rows.append(
            f"final  {state.border}:{leaf} "
            f"{'up' if state.advertised else 'down'} "
            f"physical={','.join(state.physically_reachable) or '-'}"
        )
    return rows


def summary_invariant_holds(result: ReplayResult) -> bool:
    """No stale or missing advertisement in the *final* state."""
    return all(
        (s.advertised == bool(s.physically_reachable)) for s in result.summaries
    )


# ---------------------------------------------------------------------------
# Stale-message experiment
# ---------------------------------------------------------------------------


def stale_message_demo(topo: Topology, u: str, v: str) -> List[Tuple[str, bool, List[str]]]:
    """Replay a reordering where an old ``down`` arrives after a new ``up``.

    Returns ``(label, guarded_view_usable, unguarded_paths)`` for both policy
    settings.  ``guarded_view_usable`` True while the unguarded run loses the
    path is the concrete cost of omitting the version guard.
    """
    from .engine import Delta, Message, Replay

    rows: List[Tuple[str, bool, List[str]]] = []
    for strict in (True, False):
        replay = Replay(topo, "incremental", strict_versions=strict)
        replay.deliver(v, Message("link", 2, 0, delta=Delta(u, v, True, 2)))
        replay.step(v)
        replay.deliver(v, Message("link", 1, 0, delta=Delta(u, v, False, 1)))
        replay.step(v)
        usable = replay.views[v].is_usable(v, u)
        lost = [p.label() for p in replay.result().lost]
        rows.append((f"strict_versions={strict}", usable, lost))
    return rows


def version_guard_effect(topo: Topology, u: str, v: str) -> Optional[str]:
    """A human-readable line describing what the guard prevents, or None."""
    guarded, unguarded = stale_message_demo(topo, u, v)
    if guarded[1] and not unguarded[1]:
        return (
            f"{v} keeps {v}->{u} usable with the version guard; without it the "
            f"delayed down resurrects and this path is lost: {unguarded[2]}"
        )
    return None
